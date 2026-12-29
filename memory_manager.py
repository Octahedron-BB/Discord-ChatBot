# memory_manager.py - Incremental Discord chat ingestion, dynamic recent context, and feedback loop

import os
import re
import gc
import csv
import io
import json
import hashlib
from datetime import datetime
import config


class MemoryManager:
    def __init__(self, db_collection, embed_model, brain):
        self.db = db_collection
        self.embed_model = embed_model
        self.brain = brain

    # ------------------------------------------------------------------
    # Owner identification & message cleaning
    # ------------------------------------------------------------------
    @staticmethod
    def _is_owner(author_id: str = "", author_name: str = "", author_nickname: str = "") -> bool:
        owner_id = getattr(config, "OWNER_DISCORD_ID", 0)
        if owner_id and str(author_id).strip() == str(owner_id):
            return True

        candidates = {
            str(n).strip().lower()
            for n in (
                list(getattr(config, "OWNER_NAMES", []))
                + [getattr(config, "TARGET_USER_NAME", "me"), "me", "我"]
            )
            if str(n).strip()
        }
        for name in (author_name, author_nickname):
            if name and str(name).strip().lower() in candidates:
                return True
        return False

    @staticmethod
    def _clean_discord_text(text: str, embeds: list = None, attachments: list = None) -> str:
        content = (text or "").strip()
        content = re.sub(r"https?://\S+", "[Shared Link]", content).strip()

        embed_details = []
        for eb in embeds or []:
            if not isinstance(eb, dict):
                continue
            title = (eb.get("title") or "").strip()
            desc = (eb.get("description") or "").strip().replace("\n", " ")
            if title:
                embed_details.append(f"Title: {title}")
            if desc:
                short_desc = (desc[:60] + "...") if len(desc) > 60 else desc
                embed_details.append(f"Brief: {short_desc}")
        if embed_details:
            tag = " [" + " | ".join(embed_details) + "]"
            content = (content + tag).strip()

        if attachments:
            has_img = False
            for att in attachments:
                if isinstance(att, dict):
                    fname = str(att.get("fileName") or att.get("filename") or "").lower()
                    if any(fname.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
                        has_img = True
                        break
                elif isinstance(att, str) and any(ext in att.lower() for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
                    has_img = True
                    break
            tag = "[Image]" if has_img else "[Attachment]"
            content = f"{content} {tag}".strip()

        return content.strip()

    @staticmethod
    def _parse_iso_timestamp(raw_ts: str) -> datetime | None:
        if not raw_ts:
            return None
        s = str(raw_ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Python 3.10 compatibility: normalize timezone or fractional seconds if needed
        try:
            return datetime.fromisoformat(s)
        except Exception:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s[:26], fmt)
            except Exception:
                continue
        return None

    @staticmethod
    def _split_into_sessions(messages: list[dict]) -> list[list[dict]]:
        # Ensure descending exports (e.g., Discord official Data Package) are sorted oldest -> newest
        valid_ts = [m["_ts"] for m in messages if m.get("_ts") is not None]
        if len(valid_ts) >= 2:
            first_cmp = valid_ts[0].replace(tzinfo=None)
            last_cmp = valid_ts[-1].replace(tzinfo=None)
            if first_cmp > last_cmp:
                messages = sorted(
                    messages,
                    key=lambda m: (m.get("_ts") is None, m["_ts"].replace(tzinfo=None) if m.get("_ts") else datetime.min),
                )

        split_seconds = getattr(config, "SESSION_SPLIT_TIME", 1800)
        sessions = []
        current_session = []
        last_ts = None

        for msg in messages:
            ts = msg.get("_ts")
            clean_msg = {
                "role": msg["role"],
                "text": msg["text"],
                "time": msg.get("time", ""),
            }
            if last_ts is not None and ts is not None:
                try:
                    gap = (ts.replace(tzinfo=None) - last_ts.replace(tzinfo=None)).total_seconds()
                    if gap > split_seconds and current_session:
                        sessions.append(current_session)
                        current_session = []
                except Exception:
                    pass
            current_session.append(clean_msg)
            if ts is not None:
                last_ts = ts

        if current_session:
            sessions.append(current_session)
        return sessions

    # ------------------------------------------------------------------
    # Discord Chat Parsers
    # ------------------------------------------------------------------
    @classmethod
    def parse_discord_exporter_json(cls, data: dict, after_date: str = "") -> list[list[dict]]:
        """Parse DiscordChatExporter JSON format ({'messages': [...]})."""
        raw_messages = data.get("messages", []) or []
        aliases = getattr(config, "FRIEND_ALIASES", {}) or {}
        parsed = []

        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            author = msg.get("author") or {}
            if author.get("isBot"):
                continue

            raw_ts = msg.get("timestamp") or ""
            dt = cls._parse_iso_timestamp(raw_ts)
            time_str = dt.strftime("%Y-%m-%d %H:%M:%S") if dt else str(raw_ts)[:19]
            if after_date and time_str and time_str <= after_date:
                continue

            aid = str(author.get("id") or "")
            aname = str(author.get("name") or "Unknown")
            anick = str(author.get("nickname") or "")
            role = "me" if cls._is_owner(aid, aname, anick) else aliases.get(aid, anick or aname)

            text = cls._clean_discord_text(
                msg.get("content", ""),
                embeds=msg.get("embeds", []),
                attachments=msg.get("attachments", []),
            )
            if not text:
                continue

            parsed.append({"role": role, "text": text, "time": time_str, "_ts": dt})

        return cls._split_into_sessions(parsed)

    @classmethod
    def parse_discord_official_export(cls, raw_text: str, filename: str = "", after_date: str = "") -> list[list[dict]]:
        """Parse Discord official Data Package messages.json or messages.csv."""
        parsed = []
        fname_lower = (filename or "").lower()

        if fname_lower.endswith(".csv") or raw_text.lstrip().startswith(("ID,Timestamp,Contents", "\ufeffID,Timestamp,Contents")):
            reader = csv.DictReader(io.StringIO(raw_text.lstrip("\ufeff")))
            rows = list(reader)
        else:
            data = json.loads(raw_text)
            rows = data if isinstance(data, list) else []

        for row in rows:
            if not isinstance(row, dict):
                continue
            contents = (row.get("Contents") or "").strip()
            if contents.startswith(("!", "！")):
                continue
            att_raw = row.get("Attachments") or ""
            if isinstance(att_raw, str):
                attachments = [a.strip() for a in att_raw.split(",") if a.strip()] if att_raw.strip() else []
            elif isinstance(att_raw, list):
                attachments = att_raw
            else:
                attachments = []
            text = cls._clean_discord_text(contents, attachments=attachments)
            if not text:
                continue
            raw_ts = row.get("Timestamp") or ""
            dt = cls._parse_iso_timestamp(raw_ts)
            time_str = dt.strftime("%Y-%m-%d %H:%M:%S") if dt else str(raw_ts)[:19]
            if after_date and time_str and time_str <= after_date:
                continue
            parsed.append({"role": "me", "text": text, "time": time_str, "_ts": dt})

        # Sort chronologically ascending (oldest -> newest)
        if parsed:
            parsed.sort(
                key=lambda m: (m.get("_ts") is None, m["_ts"].replace(tzinfo=None) if m.get("_ts") else datetime.min)
            )

        return cls._split_into_sessions(parsed)

    @classmethod
    def parse_plain_chat_text(cls, raw_text: str) -> list[list[dict]]:
        """
        Parse plain-text dialogues in either:
        1. `Name: message` / `我: message` / `me: message`
        2. Discord client copy-paste format (`Username — 2026/...` or `Username — 今天/昨天 ...`)
        """
        if not raw_text or not raw_text.strip():
            return []

        lines = [l.rstrip() for l in raw_text.splitlines()]
        header_re = re.compile(
            r'^(.+?)\s+[—–-]{1,2}\s+(?:\d{4}[/-]\d{1,2}[/-]\d{1,2}|今天|昨天|Today|Yesterday|\d{1,2}:\d{2}).*$'
        )
        colon_re = re.compile(r'^([^:：\n]{1,32})[:：]\s*(.+)$')

        messages = []
        current_role = None

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue

            hm = header_re.match(line)
            if hm:
                speaker = hm.group(1).strip()
                current_role = "me" if cls._is_owner(author_name=speaker) else speaker
                continue

            cm = colon_re.match(line)
            if cm:
                speaker = cm.group(1).strip()
                content = cm.group(2).strip()
                if speaker.lower() in ("http", "https"):
                    # Avoid treating a bare URL line as speaker: content
                    if current_role and messages:
                        messages[-1]["text"] = (messages[-1]["text"] + " [Shared Link]").strip()
                    continue
                role = "me" if cls._is_owner(author_name=speaker) else speaker
                cleaned = cls._clean_discord_text(content)
                if cleaned:
                    messages.append({"role": role, "text": cleaned, "time": "", "_ts": None})
                current_role = role
                continue

            if current_role:
                cleaned = cls._clean_discord_text(line)
                if cleaned:
                    messages.append({"role": current_role, "text": cleaned, "time": "", "_ts": None})

        return [messages] if messages else []

    # ------------------------------------------------------------------
    # SHA-1 Deduplicated Incremental Ingestion
    # ------------------------------------------------------------------
    def _existing_ids_in_db(self, candidate_ids: list[str]) -> set[str]:
        existing = set()
        chunk_size = 200
        for i in range(0, len(candidate_ids), chunk_size):
            chunk = candidate_ids[i:i + chunk_size]
            try:
                res = self.db.get(ids=chunk, include=[])
                for found_id in (res.get("ids") or []):
                    existing.add(found_id)
            except Exception as e:
                print(f"⚠️ [Memory] Failed checking existing IDs: {e}")
        return existing

    def ingest_sessions(
        self,
        sessions: list[list[dict]],
        source_tag: str = "discord_ingest",
        update_context: bool = True,
    ) -> dict:
        window_size = getattr(config, "WINDOW_SIZE", 5)
        step = getattr(config, "STEP", 3)

        total_messages = sum(len(s) for s in sessions)
        candidate_docs = {}
        candidate_metas = {}

        for session in sessions:
            if not session:
                continue
            if len(session) < window_size:
                windows = [session]
            else:
                windows = [session[i:i + window_size] for i in range(0, len(session) - window_size + 1, step)]
                # Ensure tail messages containing owner speech aren't dropped
                if (len(session) - window_size) % step != 0:
                    windows.append(session[-window_size:])

            for win in windows:
                if not any(m.get("role") == "me" for m in win):
                    continue
                context_block = "\n".join(f"{m['role']}: {m['text']}" for m in win if m.get("text"))
                if not context_block:
                    continue
                doc = f"passage: {context_block}"
                doc_id = f"ingested_{hashlib.sha1(doc.encode('utf-8')).hexdigest()[:16]}"
                if doc_id not in candidate_docs:
                    candidate_docs[doc_id] = doc
                    candidate_metas[doc_id] = {
                        "source": source_tag,
                        "session_start": win[0].get("time") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }

        all_ids = list(candidate_docs.keys())
        total_windows = len(all_ids)
        if not all_ids:
            return {
                "total_messages": total_messages,
                "total_windows": 0,
                "added": 0,
                "skipped_duplicates": 0,
                "context_updated": False,
                "new_ids": [],
            }

        existing = self._existing_ids_in_db(all_ids)
        new_ids = [doc_id for doc_id in all_ids if doc_id not in existing]
        skipped = total_windows - len(new_ids)

        batch_size = 16
        for i in range(0, len(new_ids), batch_size):
            b_ids = new_ids[i:i + batch_size]
            b_docs = [candidate_docs[k] for k in b_ids]
            b_metas = [candidate_metas[k] for k in b_ids]
            embeddings = self.embed_model.encode(b_docs, normalize_embeddings=True).tolist()
            self.db.upsert(
                ids=b_ids,
                embeddings=embeddings,
                documents=b_docs,
                metadatas=b_metas,
            )
            del embeddings
            gc.collect()

        # Collect up to 50 recent "me:" lines from newly added windows
        context_updated = False
        if update_context and new_ids:
            new_me_samples = []
            seen_lines = set()
            for doc_id in reversed(new_ids):
                for line in candidate_docs[doc_id].replace("passage: ", "").splitlines():
                    if line.startswith("me:"):
                        text = line[3:].strip()
                        if text and text != "[Shared Link]" and text not in seen_lines:
                            seen_lines.add(text)
                            new_me_samples.append(text)
                            if len(new_me_samples) >= 50:
                                break
                if len(new_me_samples) >= 50:
                    break
            new_me_samples.reverse()
            if new_me_samples:
                context_updated = self.update_recent_context(new_me_samples)

        return {
            "total_messages": total_messages,
            "total_windows": total_windows,
            "added": len(new_ids),
            "skipped_duplicates": skipped,
            "context_updated": context_updated,
            "new_ids": new_ids,
        }

    def ingest_file(
        self,
        file_path: str,
        filename: str = None,
        source_tag: str = "discord_ingest",
        after_date: str = "",
        update_context: bool = True,
    ) -> dict:
        """Auto-detect Discord export format and incrementally ingest into ChromaDB."""
        name = filename or os.path.basename(file_path)
        with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
            raw_text = f.read()

        stripped = raw_text.lstrip()
        fmt = "plain_text"
        sessions = []

        if name.lower().endswith(".json") or stripped.startswith(("{", "[")):
            try:
                parsed_json = json.loads(raw_text)
                if isinstance(parsed_json, dict) and "messages" in parsed_json:
                    fmt = "discord_exporter_json"
                    sessions = self.parse_discord_exporter_json(parsed_json, after_date=after_date)
                elif isinstance(parsed_json, list):
                    fmt = "discord_official_json"
                    sessions = self.parse_discord_official_export(raw_text, name, after_date=after_date)
                else:
                    fmt = "plain_text"
                    sessions = self.parse_plain_chat_text(raw_text)
            except Exception:
                fmt = "plain_text"
                sessions = self.parse_plain_chat_text(raw_text)
        elif name.lower().endswith(".csv") or stripped.startswith("ID,Timestamp,Contents"):
            fmt = "discord_official_csv"
            sessions = self.parse_discord_official_export(raw_text, name, after_date=after_date)
        else:
            fmt = "plain_text"
            sessions = self.parse_plain_chat_text(raw_text)

        stats = self.ingest_sessions(sessions, source_tag=source_tag, update_context=update_context)
        stats["format"] = fmt
        return stats

    def ingest_text(self, raw_text: str, source_tag: str = "manual_learn") -> dict:
        """Parse and ingest a pasted multi-line chat snippet."""
        sessions = self.parse_plain_chat_text(raw_text)
        stats = self.ingest_sessions(sessions, source_tag=source_tag, update_context=True)
        stats["format"] = "plain_text"
        return stats

    # ------------------------------------------------------------------
    # Dynamic Recent Context (recent_context.md)
    # ------------------------------------------------------------------
    def load_recent_context(self) -> str:
        path = getattr(config, "RECENT_CONTEXT_PATH", os.path.join(config.BASE_DIR, "recent_context.md"))
        if not os.path.exists(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception as e:
            print(f"⚠️ [Memory] Failed to read recent context: {e}")
            return ""

    def clear_recent_context(self):
        path = getattr(config, "RECENT_CONTEXT_PATH", os.path.join(config.BASE_DIR, "recent_context.md"))
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception as e:
                print(f"⚠️ [Memory] Failed to clear recent context: {e}")

    def update_recent_context(self, new_samples: list[str]) -> bool:
        if not new_samples:
            return False
        existing = self.load_recent_context()
        today = datetime.now().strftime("%Y-%m-%d")
        sample_block = "\n".join(f"- {s}" for s in new_samples[-50:])

        prompt = f"""
请根据「原有的近期状态」和「新增的真实发言」，更新一份简短的角色近期近况备忘录。

[今天日期]: {today}

[原有的近期状态]:
{existing or "(暂无)"}

[新增的真实发言样本]:
{sample_block}

要求：
1. 提炼近期关注的事物、正在玩的游戏/看的番、生活近况、情绪状态或常用新梗。
2. 最多 10 条简短 bullet（每条用 `- ` 开头），总字数控制在 400 字以内。
3. 自然淘汰已经过时或与新状态冲突的旧条目；只写事实与偏好，不要编造未出现的细节。
4. 直接输出 bullet 列表，不要加标题或多余解释。
"""
        try:
            updated = (self.brain.generate_text(prompt) or "").strip()
            if not updated:
                return False
            path = getattr(config, "RECENT_CONTEXT_PATH", os.path.join(config.BASE_DIR, "recent_context.md"))
            with open(path, "w", encoding="utf-8") as f:
                f.write(updated + "\n")
            return True
        except Exception as e:
            print(f"⚠️ [Memory] Failed to update recent context: {e}")
            return False

    # ------------------------------------------------------------------
    # Bot Reply History (for reaction / !fix lookup)
    # ------------------------------------------------------------------
    def _load_reply_history(self) -> dict:
        path = getattr(config, "REPLY_HISTORY_PATH", os.path.join(config.BASE_DIR, "bot_reply_history.json"))
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as e:
            print(f"⚠️ [Memory] Failed to load reply history: {e}")
            return {}

    def record_bot_reply(self, message_ids: list[int], user_input: str, bot_reply: str, partner_name: str, channel_id: int):
        if not message_ids:
            return
        path = getattr(config, "REPLY_HISTORY_PATH", os.path.join(config.BASE_DIR, "bot_reply_history.json"))
        history = self._load_reply_history()
        record = {
            "user_input": (user_input or "").strip(),
            "bot_reply": (bot_reply or "").strip(),
            "partner_name": partner_name or getattr(config, "DEFAULT_FRIEND_NAME", "friend"),
            "channel_id": int(channel_id),
            "timestamp": datetime.now().isoformat(),
        }
        for mid in message_ids:
            history[str(mid)] = record
        # Retain latest 200 entries
        if len(history) > 200:
            keys_to_keep = list(history.keys())[-200:]
            history = {k: history[k] for k in keys_to_keep}
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"⚠️ [Memory] Failed to save reply history: {e}")

    def get_bot_reply(self, message_id: int | str) -> dict | None:
        return self._load_reply_history().get(str(message_id))

    # ------------------------------------------------------------------
    # Learned Rules (learned_rules.json)
    # ------------------------------------------------------------------
    def load_rules(self) -> list[dict]:
        path = getattr(config, "LEARNED_RULES_PATH", os.path.join(config.BASE_DIR, "learned_rules.json"))
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception as e:
            print(f"⚠️ [Memory] Failed to load learned rules: {e}")
            return []

    def _save_rules(self, rules: list[dict]):
        path = getattr(config, "LEARNED_RULES_PATH", os.path.join(config.BASE_DIR, "learned_rules.json"))
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rules, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"⚠️ [Memory] Failed to save learned rules: {e}")

    def _consolidate_rules(self, rules: list[dict]) -> list[dict]:
        listing = "\n".join(f"- {r.get('rule', '')}" for r in rules if r.get("rule"))
        prompt = f"""
以下是聊天机器人从历史反馈中积累的表达注意事项列表（已超过精简上限）：
{listing}

请将重复或相似的规则合并精简，保留最关键、最可执行的 **最多 10 条** 规则。
每条一行，用 `- ` 开头，每条不超过 25 个字，不要加编号或额外解释。
"""
        try:
            raw = (self.brain.generate_text(prompt) or "").strip()
            merged = []
            now_iso = datetime.now().isoformat()
            for line in raw.splitlines():
                cleaned = re.sub(r'^[-*•\d.)、\s]+', '', line).strip()
                if cleaned:
                    merged.append({
                        "id": f"rule_{hashlib.sha1(cleaned.encode('utf-8')).hexdigest()[:8]}",
                        "rule": cleaned,
                        "source": "consolidated",
                        "created_at": now_iso,
                    })
            if merged:
                return merged[:10]
        except Exception as e:
            print(f"⚠️ [Memory] Rule consolidation failed: {e}")
        return rules[-10:]

    def add_rule(self, rule_text: str, source: str = "manual") -> dict:
        clean = re.sub(r'^[-*•\d.)、\s]+', '', (rule_text or "").strip()).strip()
        if not clean:
            return {}
        rules = self.load_rules()
        for existing in rules:
            if existing.get("rule", "").strip() == clean:
                return existing

        entry = {
            "id": f"rule_{hashlib.sha1(clean.encode('utf-8')).hexdigest()[:8]}",
            "rule": clean,
            "source": source,
            "created_at": datetime.now().isoformat(),
        }
        rules.append(entry)
        if len(rules) > 12:
            rules = self._consolidate_rules(rules)
        self._save_rules(rules)
        return entry

    def delete_rule(self, index_1based: int) -> tuple[bool, str]:
        rules = self.load_rules()
        if index_1based < 1 or index_1based > len(rules):
            return False, f"无效编号 `{index_1based}`（当前共 {len(rules)} 条规则）。"
        removed = rules.pop(index_1based - 1)
        self._save_rules(rules)
        return True, removed.get("rule", "")

    def clear_rules(self):
        self._save_rules([])

    def get_rules_prompt_block(self) -> str:
        rules = self.load_rules()
        if not rules:
            return ""
        lines = [f"- {r.get('rule', '').strip()}" for r in rules if r.get("rule", "").strip()]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Feedback Loop (👍 / 👎 / !fix)
    # ------------------------------------------------------------------
    def record_thumbs_up(self, message_id: int | str, user_input: str, bot_reply: str, partner_name: str) -> dict:
        u = (user_input or "").strip() or "[日常开聊]"
        b = (bot_reply or "").strip()
        if not b:
            return {"id": "", "saved": False}
        partner = partner_name or getattr(config, "DEFAULT_FRIEND_NAME", "friend")
        doc = f"passage: {partner}: {u}\nme: {b}"
        doc_id = f"gold_{hashlib.sha1(doc.encode('utf-8')).hexdigest()[:16]}"
        emb = self.embed_model.encode([doc], normalize_embeddings=True).tolist()
        self.db.upsert(
            ids=[doc_id],
            embeddings=emb,
            documents=[doc],
            metadatas=[{
                "source": "gold_example",
                "message_id": str(message_id),
                "created_at": datetime.now().isoformat(),
            }],
        )
        return {"id": doc_id, "saved": True}

    def record_thumbs_down(self, persona_text: str, user_input: str, bot_reply: str, partner_name: str) -> str:
        current_rules = self.get_rules_prompt_block() or "(暂无)"
        prompt = f"""
你正在帮助聊天机器人根据用户的 👎 负面反馈提炼一条简短的避坑规则。

[角色人设]:
{persona_text}

[已有规则]:
{current_rules}

[本次被点 👎 的对话]:
对方 ({partner_name}): "{user_input}"
机器人回复: "{bot_reply}"

请分析这句回复最可能哪里不符合角色人设或自然好友聊天习惯（例如：太长、像客服、说教、硬接梗、滥用 emoji、重复口头禅、没接住上下文等），并提炼出 **1 条** 简短、可执行的避坑规则（不超过 25 个字）。
直接输出这条规则文本本身，不要加引号、序号或任何解释。
"""
        extracted = (self.brain.generate_text(prompt) or "").strip()
        extracted = re.sub(r'^["\'`“”‘’]+|["\'`“”‘’]+$', '', extracted.splitlines()[0]).strip()
        if not extracted:
            extracted = "回复保持简短随性，避免刻板或客服化表达"
        saved = self.add_rule(extracted, source="thumbs_down")
        return saved.get("rule", extracted)

    @staticmethod
    def _parse_json_object(raw_text: str) -> dict:
        if not raw_text:
            return {}
        text = raw_text.strip()
        text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```$', '', text).strip()
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            pass
        m = re.search(r'\{[\s\S]*\}', text)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                pass
        return {}

    def apply_fix(self, persona_text: str, user_input: str, bot_reply: str, partner_name: str, fix_instruction: str) -> dict:
        instruction = (fix_instruction or "").strip()
        if not instruction:
            return {"rule": "", "ideal_reply": "", "gold_id": ""}

        prompt = f"""
用户在管理员修正指令 `!fix` 中给出了一条反馈，请从中提取「避坑规则」和/或「理想示范回复」。

[原对话]:
对方 ({partner_name}): "{user_input}"
原机器人回复: "{bot_reply}"

[用户修正指示]:
"{instruction}"

请严格输出合法 JSON 对象，不要附加任何解释或 markdown：
{{"rule": "简短可执行规则（<=25字，没有则留空字符串）", "ideal_reply": "用户明确给出的示范回复原文（没有则留空字符串）"}}

判断提示：
- 若用户写了类似「我会回：...」「应该回：...」「示范：...」，把冒号后的内容原样填入 `ideal_reply`，并可顺手概括一条简短 `rule`（也可留空）。
- 若用户只指出问题（如「语气太像客服了」「别用这个emoji」），则只填 `rule`，`ideal_reply` 留空。
"""
        raw = ""
        try:
            raw = self.brain.generate_text(prompt)
        except Exception as e:
            print(f"⚠️ [Memory] apply_fix LLM extraction failed: {e}")

        parsed = self._parse_json_object(raw)
        rule_text = str(parsed.get("rule") or "").strip()
        ideal_reply = str(parsed.get("ideal_reply") or "").strip()

        gold_id = ""
        if ideal_reply:
            gold_res = self.record_thumbs_up("manual_fix", user_input, ideal_reply, partner_name)
            gold_id = gold_res.get("id", "")

        saved_rule = ""
        if rule_text:
            saved_rule = self.add_rule(rule_text, source="manual_fix").get("rule", rule_text)
        elif not ideal_reply:
            # Fallback: save the raw instruction directly as a rule
            saved_rule = self.add_rule(instruction[:40], source="manual_fix").get("rule", instruction[:40])

        return {
            "rule": saved_rule,
            "ideal_reply": ideal_reply,
            "gold_id": gold_id,
        }
