# -*- coding: utf-8 -*-
"""bridge.reader — 读取层适配器

主通道：wechatauto-replica（DB 解密，已验证可用）
备通道：wx-cli（需管理员 wx init，未启用）

对外统一接口：
    Reader.self_info()               -> dict
    Reader.list_sessions()           -> list
    Reader.fetch(chat_id, limit)     -> list[Msg]
    Reader.poll(chat_id, cursor)     -> (new_msgs, new_cursor)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, asdict
from typing import Any

from bridge.paths import ROOT

LOG = logging.getLogger("reader")


def _msg_sort_key(m) -> tuple:
    """按时间戳 + 数值 local_id 排序；同秒消息必须稳定且游标可前进（F-113）。

    旧实现从 msg_key 末段取 local_id：常见格式 `{chat_id}:{local_id}`；
    但 local_id 缺失或 key 后缀为哈希时回退 0。现在直接优先读 `Msg.local_id`，
    再回退 msg_key 的数值尾段，最后以 key 作稳定 tie-break。
    """
    key = str(getattr(m, "msg_key", "") or "")
    local_id = getattr(m, "local_id", None)
    if local_id not in (None, ""):
        try:
            lid = int(local_id)
        except (TypeError, ValueError):
            lid = 0
    else:
        tail = key.rsplit(":", 1)[-1]
        lid = int(tail) if tail.isdigit() else 0
    return (int(getattr(m, "ts", 0) or 0), lid, key)


def _mention_from_source(source: Any) -> tuple[str, list[str] | None]:
    """从可信来源 XML 提取 @ 账号清单（CO-R10-006）。

    返回 (mention_meta, mention_ids)：
      · unavailable / None：来源缺失或没有 atuserlist（不得从正文/引用推断）；
      · confirmed_empty / []：来源明确给出空 @ 清单；
      · accounts / [wxid...]：来源给出被 @ 的账号清单。
    """
    if source is None:
        return "unavailable", None
    try:
        if isinstance(source, (bytes, bytearray)):
            source = bytes(source).decode("utf-8", "replace")
        if not isinstance(source, str) or not source.strip():
            return "unavailable", None
        from bridge.groups import extract_mention_ids
        ids = extract_mention_ids(source)
    except Exception:
        return "unavailable", None
    if ids is None:
        return "unavailable", None
    return ("accounts" if ids else "confirmed_empty"), ids


@dataclass
class Msg:
    msg_key: str
    chat_id: str
    sender: str
    direction: str          
    msg_type: str
    content: str
    media_path: str | None
    ts: int
    local_id: int | None = None    
    shard: str | None = None       
    mention_ids: list[str] | None = None
    mention_meta: str = "unavailable"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def is_media(self) -> bool:
        t = self.msg_type or ""
        return any(k in t for k in ("图片", "文件", "语音", "视频", "表情", "动画"))


def _make_key(chat_id: str, local_id: Any, ts: int, content: str,
              sender: str = "", direction: str = "") -> str:
    """幂等键：优先 local_id；缺失则用 时间+发送者+方向+内容哈希。
    ★ F-160：原哈希只含 ts|content——同秒同文不同发送者会生成相同键被静默合并。
      加入 sender/direction 保留可区分性，同时仍可按 (chat,ts,seq) 稳定重读。
    """
    if local_id not in (None, "", 0):
        return f"{chat_id}:{local_id}"
    h = hashlib.sha1(f"{ts}|{sender}|{direction}|{content}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"{chat_id}:h{h}"


class ReplicaReader:
    """基于 wechatauto-replica 的读取实现。"""

    def __init__(self, self_wxid: str = ""):
        from wechatauto import WeChatDB  
        self.db = WeChatDB()
        self.self_wxid = self_wxid or (self.db.get_self_info() or {}).get("username", "")
        
        
        if not self.self_wxid:
            raise RuntimeError(
                "读取层无法确定本人 wxid（config.wechat.self_wxid 为空且 get_self_info 无返回）；"
                "为避免把出站消息当入站、助手自问自答，拒绝启动")

    def self_info(self) -> dict:
        try:
            return self.db.get_self_info() or {}
        except Exception as e:
            return {"error": repr(e)}

    def list_sessions(self, limit: int = 30) -> list[dict]:
        try:
            return list(self.db.get_sessions(limit=limit))
        except Exception as e:  
            
            
            LOG.warning("读取会话列表失败: %r", e)
            return []

    def _normalize(self, chat_id: str, raw: dict) -> Msg:
        sender = raw.get("sender_username") or raw.get("sender_id") or ""
        direction = "out" if str(sender) == str(self.self_wxid) else "in"
        ts = int(raw.get("create_time") or 0)
        content = raw.get("content")
        content = "" if content is None else str(content)
        mtype = str(raw.get("type") or "未知")
        mention_meta, mention_ids = ("unavailable", None)
        if str(chat_id or "").endswith("@chatroom"):
            source = raw.get("source")
            if source is None:
                source = raw.get("msg_source") if raw.get("msg_source") is not None else raw.get("source_xml")
            mention_meta, mention_ids = _mention_from_source(source)
        return Msg(
            msg_key=_make_key(chat_id, raw.get("local_id"), ts, content,
                              str(sender), direction),
            chat_id=chat_id,
            sender=str(sender),
            direction=direction,
            msg_type=mtype,
            content=content,
            media_path=raw.get("media_path"),
            ts=ts,
            local_id=raw.get("local_id"),
            shard=raw.get("shard"),
            mention_ids=mention_ids,
            mention_meta=mention_meta,
        )

    def _attach_source(self, chat_id: str, raw: dict) -> dict:
        """群消息从消息库同一行读取可信 source 字段；不把正文当元数据。"""
        if not str(chat_id or "").endswith("@chatroom") or "source" in raw:
            return raw
        if not hasattr(self.db, "get_message_row"):
            return raw
        try:
            full = self.db.get_message_row(chat_id, raw.get("local_id"), shard=raw.get("shard"))
        except TypeError:
            try:
                full = self.db.get_message_row(chat_id, raw.get("local_id"))
            except Exception:
                full = None
        except Exception:
            full = None
        if isinstance(full, dict) and "source" in full:
            out = dict(raw)
            out["source"] = full.get("source")
            return out
        return raw

    def fetch(self, chat_id: str, limit: int = 50) -> list[Msg]:
        """取最近 limit 条（时间升序）。"""
        try:
            raws = list(self.db.get_messages(chat_id, limit=limit) or [])
        except Exception as e:  
            
            LOG.warning("读取消息失败（%s）: %r", chat_id, e)
            return []
        msgs = [self._normalize(chat_id, self._attach_source(chat_id, r)) for r in raws]
        msgs.sort(key=_msg_sort_key)
        return msgs

    def fetch_all(self, chat_id: str, *, page: int = 5000,
                  max_messages: int = 50000) -> list[Msg]:
        
        return self.fetch(chat_id, limit=max(1, int(max_messages)))

    _BACKFILL_LIMIT = 500

    def poll(self, chat_id: str, last_key: str | None, lookback: int = 50) -> tuple[list[Msg], str | None]:
        """增量轮询。返回 (新消息, 新游标)。

        ★ v2.3.1 P0-2 三级策略：
          ① 游标在窗口内 → 正常增量；
          ② 游标滚出小窗口 → 大窗口(500)回捞一次，取游标之后的部分；
          ③ 大窗口也找不到游标（停机超长积压）→ 全量回捞入库。
             重复消息由 loop 的 msg_key 幂等写入过滤；陈旧消息由
             stale_skip_seconds 护栏只存档不回复——不会造成重复回复。
        """
        msgs = self.fetch(chat_id, limit=lookback)
        if not msgs:
            return [], last_key
        if last_key is None:
            return msgs, msgs[-1].msg_key
        idx = next((i for i, m in enumerate(msgs) if m.msg_key == last_key), None)
        if idx is not None:
            new = msgs[idx + 1:]
            return new, (new[-1].msg_key if new else last_key)
        
        big = self.fetch(chat_id, limit=self._BACKFILL_LIMIT)
        if big:
            bidx = next((i for i, m in enumerate(big) if m.msg_key == last_key), None)
            if bidx is not None:
                new = big[bidx + 1:]
                return new, (new[-1].msg_key if new else last_key)
            
            
            allmsgs = self.fetch_all(chat_id, max_messages=50000)
            aidx = next((i for i, m in enumerate(allmsgs) if m.msg_key == last_key), None)
            if aidx is not None:
                new = allmsgs[aidx + 1:]
                return new, (new[-1].msg_key if new else last_key)
            return [], last_key
        return [], last_key



class WxCliReader:
    """wx-cli 读取实现（v2.9.9 W 组）。

    - 使用 `wx history <chat> --json` 做主读取（每轮按游标截取增量）；
    - `wx sessions --json` 只用于会话列表；
    - 不负责发送；发送仍走 UIA/键鼠；
    - 任何 CLI 失败都抛 WxCliError，由 FallbackReader 切 replica。
    """

    def __init__(self, cfg: dict, self_wxid: str = ""):
        self.cfg = cfg
        self.self_wxid = self_wxid or ""
        reader_cfg = cfg.get("reader", {}) or {}
        raw = str(reader_cfg.get("wx_cli_path") or "bin/wx.exe")
        self.exe = raw if os.path.isabs(raw) else os.path.join(str(ROOT), raw)
        self.timeout = float(reader_cfg.get("wx_cli_timeout_seconds") or 20)
        self.lookback = int(reader_cfg.get("initial_lookback") or 10)
        self._self_display = str((cfg.get("wechat", {}) or {}).get("self_display") or "")

    def _run(self, *args: str) -> dict:
        if not os.path.exists(self.exe):
            raise WxCliError(f"wx-cli 不存在: {self.exe}")
        try:
            
            with tempfile.TemporaryFile() as of, tempfile.TemporaryFile() as ef:
                r = subprocess.run(
                    [self.exe, *args],
                    cwd=str(ROOT), stdin=subprocess.DEVNULL,
                    stdout=of, stderr=ef, timeout=self.timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                of.seek(0); ef.seek(0)
                stdout = of.read().decode("utf-8", "replace")
                stderr = ef.read().decode("utf-8", "replace")
        except subprocess.TimeoutExpired as e:
            raise WxCliError(f"wx-cli 超时({self.timeout}s): {' '.join(args[:2])}") from e
        except OSError as e:
            raise WxCliError(f"wx-cli 启动失败: {e!r}") from e
        out = (stdout or "").strip()
        if r.returncode != 0:
            raise WxCliError(f"wx-cli 退出 {r.returncode}: {(stderr or out)[:200]}")
        if not out:
            raise WxCliError("wx-cli 无输出")
        
        start = min([i for i in (out.find("{"), out.find("[")) if i >= 0], default=-1)
        if start < 0:
            raise WxCliError(f"wx-cli 输出非 JSON: {out[:120]}")
        try:
            return json.loads(out[start:])
        except Exception as e:  
            raise WxCliError(f"wx-cli JSON 解析失败: {e!r}") from e

    def self_info(self) -> dict:
        return {"username": self.self_wxid}

    def list_sessions(self, limit: int = 30) -> list[dict]:
        d = self._run("sessions", "--json", "-n", str(max(1, limit)))
        return list(d.get("sessions") or [])

    def _normalize(self, chat_id: str, raw: dict, is_group: bool = False) -> Msg:
        sender = str(raw.get("sender") or raw.get("sender_group_nickname") or "")
        sender_username = str(raw.get("sender_username") or "")
        if is_group:
            
            
            direction = "out" if (self.self_wxid and sender_username
                                   and sender_username == self.self_wxid) else "in"
        else:
            
            if self.self_wxid and sender_username:
                direction = "out" if sender_username == self.self_wxid else "in"
            elif self._self_display and sender:
                direction = "out" if sender == self._self_display else "in"
            else:
                
                direction = "in"
        ts = int(raw.get("timestamp") or 0)
        content = raw.get("content")
        content = "" if content is None else str(content)
        mtype = str(raw.get("type") or "未知")
        mention_meta, mention_ids = ("unavailable", None)
        if is_group:
            source = raw.get("source")
            if source is None:
                source = raw.get("msg_source") if raw.get("msg_source") is not None else raw.get("source_xml")
            mention_meta, mention_ids = _mention_from_source(source)
        return Msg(
            msg_key=_make_key(chat_id, raw.get("local_id"), ts, content,
                              sender or sender_username, direction),
            chat_id=chat_id,
            sender=sender or sender_username,
            direction=direction,
            msg_type=mtype,
            content=content,
            media_path=None,
            ts=ts,
            local_id=raw.get("local_id"),
            shard=None,
            mention_ids=mention_ids,
            mention_meta=mention_meta,
        )

    def fetch(self, chat_id: str, limit: int = 50) -> list[Msg]:
        d = self._run("history", chat_id, "--json", "-n", str(max(1, limit)))
        raws = d.get("messages") or []
        is_group = bool(d.get("is_group"))
        msgs = [self._normalize(chat_id, r, is_group=is_group) for r in raws]
        msgs.sort(key=_msg_sort_key)
        return msgs

    def fetch_all(self, chat_id: str, *, page: int = 5000,
                  max_messages: int = 50000) -> list[Msg]:
        """分页读取历史（wx history 支持 --offset），超过 5000 也不会截断。"""
        page = max(1, int(page)); max_messages = max(1, int(max_messages))
        out: list[Msg] = []
        offset = 0
        while len(out) < max_messages:
            n = min(page, max_messages - len(out))
            d = self._run("history", chat_id, "--json", "-n", str(n),
                          "--offset", str(offset))
            raws = d.get("messages") or []
            if not raws:
                break
            is_group = bool(d.get("is_group"))
            out.extend(self._normalize(chat_id, r, is_group=is_group) for r in raws)
            offset += len(raws)
            if len(raws) < n:
                break
        out.sort(key=_msg_sort_key)
        return out

    _BACKFILL_LIMIT = 500

    def poll(self, chat_id: str, last_key: str | None, lookback: int = 50) -> tuple[list[Msg], str | None]:
        """按稳定 `(timestamp, numeric local_id)` 游标取新消息（F-113）。"""
        msgs = self.fetch(chat_id, limit=lookback)
        if not msgs:
            return [], last_key
        if last_key is None:
            return msgs, msgs[-1].msg_key

        
        local_idx = next((i for i, m in enumerate(msgs) if m.msg_key == last_key), None)
        if local_idx is not None:
            new = msgs[local_idx + 1:]
            return new, (new[-1].msg_key if new else last_key)

        
        big = self.fetch(chat_id, limit=self._BACKFILL_LIMIT)
        bidx = next((i for i, m in enumerate(big) if m.msg_key == last_key), None)
        if bidx is not None:
            new = big[bidx + 1:]
            return new, (new[-1].msg_key if new else last_key)

        
        
        
        
        allmsgs = self.fetch_all(chat_id, max_messages=50000)
        aidx = next((i for i, m in enumerate(allmsgs) if m.msg_key == last_key), None)
        if aidx is not None:
            new = allmsgs[aidx + 1:]
            return new, (new[-1].msg_key if new else last_key)
        
        return [], last_key


class WxCliError(RuntimeError):
    pass


class FallbackReader:
    """主读取失败自动切 replica；保留 fallback.db 给媒体/发送回读。"""

    def __init__(self, primary, fallback, cfg: dict):
        self.primary = primary
        self.fallback = fallback
        self.cfg = cfg
        self.db = getattr(fallback, "db", None)
        self.self_wxid = getattr(fallback, "self_wxid", "") or getattr(primary, "self_wxid", "")
        if hasattr(primary, "self_wxid"):
            primary.self_wxid = self.self_wxid
        reader_cfg = cfg.get("reader", {}) or {}
        self.fail_threshold = int(reader_cfg.get("fallback_after_errors") or 3)
        self.retry_seconds = int(reader_cfg.get("fallback_retry_seconds") or 60)
        self._fails = 0
        self._primary_blocked_until = 0.0
        self.last_engine = "wxcli"
        self.store = None
        LOG.info("读取引擎: %s（兜底: %s）",
                 type(primary).__name__, type(fallback).__name__ if fallback else "无")

    def _call(self, name: str, *args, **kwargs):
        if self.fallback is None:
            return getattr(self.primary, name)(*args, **kwargs)
        if time.monotonic() < self._primary_blocked_until:
            return getattr(self.fallback, name)(*args, **kwargs)
        try:
            r = getattr(self.primary, name)(*args, **kwargs)
            self._fails = 0
            self.last_engine = "wxcli"
            return r
        except Exception as e:  
            self._fails += 1
            LOG.warning("wxcli 失败(%d/%d): %r；暂用 replica", self._fails, self.fail_threshold, e)
            if self._fails >= self.fail_threshold:
                self._primary_blocked_until = time.monotonic() + self.retry_seconds
                
                
                self._fails = 0
            self.last_engine = "replica"
            if self.store is not None:
                try:
                    self.store.audit("reader_wxcli_fallback", f"{name}: {e!r}"[:200])
                except Exception:  
                    pass
            return getattr(self.fallback, name)(*args, **kwargs)

    def self_info(self):
        return self._call("self_info")

    def list_sessions(self, limit: int = 30):
        return self._call("list_sessions", limit=limit)

    def fetch(self, chat_id: str, limit: int = 50):
        return self._call("fetch", chat_id, limit=limit)

    def poll(self, chat_id: str, last_key: str | None, lookback: int = 50):
        return self._call("poll", chat_id, last_key, lookback=lookback)

    def fetch_all(self, chat_id: str, *, page: int = 5000,
                  max_messages: int = 50000):
        return self._call("fetch_all", chat_id, page=page, max_messages=max_messages)

    def raw_message(self, chat_id: str, local_id) -> dict | None:
        """从 replica DB 取单条原始行（只用于引用 XML 解析，不参与主读）。"""
        if self.db is None or local_id in (None, ""):
            return None
        try:
            rows = self.db.get_messages(chat_id, limit=1000) or []
            for r in rows:
                if str(r.get("local_id")) == str(local_id):
                    return r
        except Exception as e:  
            LOG.debug("raw_message 失败: %r", e)
        return None


def build_reader(cfg: dict):
    """按配置构建读取器。"""
    engine = (cfg.get("reader", {}) or {}).get("engine", "replica")
    self_wxid = (cfg.get("wechat", {}) or {}).get("self_wxid", "")
    if engine == "replica":
        return ReplicaReader(self_wxid)
    if engine in ("wxcli", "wx-cli"):
        primary = WxCliReader(cfg, self_wxid)
        fallback = None
        if str((cfg.get("reader", {}) or {}).get("fallback") or "replica") == "replica":
            try:
                fallback = ReplicaReader(self_wxid)
            except Exception as e:  
                LOG.warning("replica 兜底初始化失败（仅 wxcli）: %r", e)
        return FallbackReader(primary, fallback, cfg)
    raise ValueError(f"未知读取引擎: {engine}")


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并：override 覆盖 base 的同名键。"""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out









_CFG_CACHE: dict = {}


def _cfg_sig(path: str) -> tuple:
    """三份配置文件（主/密钥/override）的签名；任一改动即失效。"""
    base = os.path.dirname(os.path.abspath(path))
    sig = []
    for p in (path, os.path.join(base, "config.secret.yaml"),
              os.path.join(base, "config.override.yaml")):
        try:
            st = os.stat(p)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def load_config(path: str) -> dict:
    """加载配置，按优先级合并：
       config.yaml → config.secret.yaml（密钥）→ config.override.yaml（运行时改动）
    override 由 projecta 命令写入，优先级最高，且不破坏 config.yaml 中的注释。

    v6.5.1 起带 (mtime,size) 签名缓存，返回深拷贝——调用方可以随意改返回值，
    不会污染缓存，也不会让下一次调用读到被改过的配置。
    """
    import copy
    import yaml
    key = os.path.abspath(path)
    sig = _cfg_sig(path)
    hit = _CFG_CACHE.get(key)
    if hit and hit[0] == sig:
        return copy.deepcopy(hit[1])

    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    
    
    
    _base_contacts = list(((cfg.get("wechat") or {}).get("contacts") or []))

    base = os.path.dirname(os.path.abspath(path))
    for name in ("config.secret.yaml", "config.override.yaml"):
        p = os.path.join(base, name)
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    cfg = _deep_merge(cfg, yaml.safe_load(f) or {})
            except Exception as e:  
                
                
                
                
                logging.getLogger("reader").error(
                    "附加配置 %s 读取/解析失败，本次忽略该文件：%r", name, e)
    
    try:
        _w = cfg.get("wechat") or {}
        _cur = list(_w.get("contacts") or [])
        _del = {str(x) for x in (_w.get("contact_deletes") or [])}
        if _base_contacts and _cur:
            _have = {str(c.get("wxid") or "") for c in _cur}
            _add = [c for c in _base_contacts
                    if str(c.get("wxid") or "") not in _have
                    and str(c.get("wxid") or "") not in _del]
            if _add:
                _w["contacts"] = _cur + _add
                logging.getLogger("reader").info(
                    "配置合并：从 config.yaml 补入 %d 个 override 未列的联系人", len(_add))
            if _del:
                _w["contacts"] = [c for c in (_w.get("contacts") or [])
                                  if str(c.get("wxid") or "") not in _del]
            cfg["wechat"] = _w
    except Exception as e:  
        logging.getLogger("reader").warning("联系人基线对账失败（不影响启动）：%r", e)
    
    
    sec = cfg.get("security") or {}
    if sec.get("confirm_phrase") and not (
            sec.get("confirm_phrase_hash") and sec.get("confirm_phrase_salt")):
        if os.path.exists(os.path.join(base, "config.override.yaml")):
            logging.getLogger("reader").warning(
                "override 已启用但缺 confirm_phrase_hash/salt，"
                "清空明文执行词（fail-closed），需重新在控制台设置")
            cfg["security"] = dict(sec, confirm_phrase="")
    
    if sig is not None:
        try:
            _CFG_CACHE[key] = (sig, copy.deepcopy(cfg))
        except Exception:  
            pass
    return cfg


if __name__ == "__main__":
    cfg = load_config(os.path.join(os.path.dirname(__file__), "..", "config.yaml"))
    r = build_reader(cfg)
    print("self:", r.self_info())
    for s in r.list_sessions(10):
        print(" session:", s)
    target = cfg["wechat"]["target_wxid"]
    msgs = r.fetch(target, limit=5)
    print(f"target={target} 最近 {len(msgs)} 条:")
    for m in msgs:
        print("  ", m.ts, m.direction, m.msg_type, repr(m.content)[:80])
