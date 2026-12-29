import os
import re
import json
import time
import random
import chromadb
import torch
import asyncio
from sentence_transformers import SentenceTransformer
from brain import ChatBrain
from memory_manager import MemoryManager
from datetime import datetime, timedelta
import config

class TwinEnhancements:
    @staticmethod
    def _typo_single_line(text: str, probability: float) -> str:
        if len(text) < 2 or "http://" in text or "https://" in text:
            return text
        if random.random() > probability:
            return text
        text_list = list(text)
        typo_type = random.choice(['swap', 'double', 'skip'])
        idx = random.randint(0, len(text_list) - 2)

        if typo_type == 'swap':
            text_list[idx], text_list[idx+1] = text_list[idx+1], text_list[idx]
        elif typo_type == 'double':
            text_list.insert(idx, text_list[idx])
        elif typo_type == 'skip':
            text_list.pop(idx)
        return "".join(text_list)

    @staticmethod
    def apply_typo(text, probability=None):
        if probability is None:
            probability = getattr(config, 'TYPO_PROBABILITY', 0.005)
        if not text:
            return text
        if "\n" in text:
            lines = text.split("\n")
            return "\n".join(TwinEnhancements._typo_single_line(line, probability) for line in lines)
        return TwinEnhancements._typo_single_line(text, probability)

    @staticmethod
    def get_proactive_topic(collection):
        memories = TwinEnhancements.get_random_memories(collection, n=1)
        return memories[0] if memories else None

    @staticmethod
    def get_random_memories(collection, n: int = 3) -> list[str]:
        try:
            count = collection.count()
            if count == 0:
                return []
            sample_size = min(n, count)
            indices = random.sample(range(count), sample_size)
            memories = []
            seen = set()
            for idx in indices:
                random_memory = collection.get(limit=1, offset=idx)
                documents = random_memory.get('documents', [])
                if documents:
                    clean = documents[0].replace("passage: ", "").strip()
                    if clean and clean not in seen:
                        seen.add(clean)
                        memories.append(clean)
            return memories
        except Exception as e:
            print(f"⚠️ Failed to retrieve random memories: {e}")
            return []

class DiscordTwin:
    def __init__(self, api_key=None, target_user=None, friend_name=None):
        self.brain = ChatBrain(api_key=api_key)
        self.device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.embed_model = SentenceTransformer(config.EMBEDDING_MODEL, device=self.device)
        db_path = getattr(config, 'DB_PATH', './discord_memory_db')
        self.db = chromadb.PersistentClient(path=db_path).get_or_create_collection(name="chat_history")
        self.enhancements = TwinEnhancements()
        self.last_interaction_time = datetime.now()
        self.target_user = target_user or getattr(config, 'TARGET_USER_NAME', 'me')
        self.friend_name = friend_name or getattr(config, 'DEFAULT_FRIEND_NAME', 'friend')
        self.conversation_buffer = []
        self.memory = MemoryManager(self.db, self.embed_model, self.brain)

    def get_persona(self):
        persona = getattr(config, 'PERSONA', '').strip()
        if not persona:
            persona = f"You are {self.target_user}, chatting naturally on Discord."
        return persona

    def get_current_mood(self, user_message: str) -> str:
        """Dynamically infer an emotional/engagement state to keep responses flexible and natural."""
        msg_lower = user_message.lower()
        if any(w in msg_lower for w in ["冷", "困", "睡", "累", "下班", "不想起", "烦", "好冷"]):
            return "有点困 / 犯懒 / 缩在被窝里不想动"
        elif any(w in msg_lower for w in ["哈哈", "草", "笑死", "卧槽", "牛逼", "好怪", "抽象"]):
            return "被逗乐 / 轻松吐槽 / 随性发笑"
        elif any(w in msg_lower for w in ["抽卡", "游戏", "更新", "池子", "沉了", "出货", "氪"]):
            return "老玩家闲聊 / 略带调侃 / 佛系心态"
        elif any(w in msg_lower for w in ["吃", "火锅", "烧烤", "奶茶", "饿", "好想吃"]):
            return "嘴馋 / 放松食客 / 想吃好吃的"
        else:
            return "随性摸鱼 / 正常闲聊"

    def get_few_shot_examples(self, user_message: str, partner_name: str = "朋友") -> list[str]:
        """
        Retrieve authentic past dialogues from ChromaDB and format them as Few-Shot in-context learning examples.
        This guides the model's brevity, sentence length, and natural tone by demonstration rather than rigid rules.
        """
        query_text = self.brain.expand_query(user_message)
        emb = self.embed_model.encode([query_text], normalize_embeddings=True).tolist()

        try:
            results = self.db.query(
                query_embeddings=emb,
                n_results=10,
                include=["documents", "metadatas"],
            )
            documents = (results.get('documents') or [[]])[0]
            metadatas = (results.get('metadatas') or [[]])[0]

            gold_examples = []
            normal_examples = []
            seen = set()

            for idx, doc in enumerate(documents):
                clean = (doc or "").replace("passage: ", "").strip()
                if not clean or clean in seen:
                    continue
                seen.add(clean)

                lines = [l.strip() for l in clean.split("\n") if l.strip()]
                if not lines:
                    continue

                formatted_lines = []
                for line in lines:
                    if line.startswith("me:"):
                        content = line[3:].strip()
                        formatted_lines.append(f"{self.target_user}: \"{content}\"")
                    elif ":" in line:
                        _, content = line.split(":", 1)
                        formatted_lines.append(f"{partner_name}: \"{content.strip()}\"")
                    else:
                        formatted_lines.append(f"{self.target_user}: \"{line}\"")

                if not formatted_lines:
                    continue

                formatted = "\n".join(formatted_lines[:5])
                meta = metadatas[idx] if idx < len(metadatas) and isinstance(metadatas[idx], dict) else {}
                if meta.get("source") == "gold_example":
                    gold_examples.append(formatted)
                else:
                    normal_examples.append(formatted)

            # Prioritize up to 2 user-approved gold examples + normal examples, max 4 total
            selected = gold_examples[:2] + normal_examples
            return selected[:4]
        except Exception as e:
            print(f"⚠️ Few-shot memory retrieval failed: {e}")
            return []

    async def respond(self, a_message, author_id=None, author_name=None, background_history=None):
        self.last_interaction_time = datetime.now()

        # Resolve partner name from aliases or display name
        partner_name = config.FRIEND_ALIASES.get(str(author_id), author_name) if author_name else self.friend_name
        if not partner_name:
            partner_name = self.friend_name

        # 1. Retrieve authentic Few-Shot dialogue examples
        few_shot_examples = self.get_few_shot_examples(a_message, partner_name=partner_name)

        # 2. Dynamic persona resolution
        persona_text = self.get_persona()
        persona_text = persona_text.replace("{{FRIEND_NAME}}", partner_name)
        persona_text = persona_text.replace("{{TARGET_USER_NAME}}", self.target_user)

        few_shot_block = ""
        if few_shot_examples:
            few_shot_block = (
                "[你过往在类似语境下的真实发言范例（严格模仿其断句长度、简短节奏与说话习惯）]:\n"
                "---\n"
                + "\n\n".join(f"范例 {i+1}:\n{ex}" for i, ex in enumerate(few_shot_examples))
                + "\n---\n"
            )

        context_block = ""
        if background_history:
            context_block = f"\n[近期频道上下文]:\n---\n{background_history}\n---\n"

        current_mood = self.get_current_mood(a_message)

        recent_ctx = self.memory.load_recent_context()
        recent_ctx_block = ""
        if recent_ctx:
            recent_ctx_block = f"\n[你近期的状态与新鲜事（自然知情即可，不必硬提）]:\n---\n{recent_ctx}\n---\n"

        rules_text = self.memory.get_rules_prompt_block()
        rules_block = ""
        if rules_text:
            rules_block = f"\n[历史反馈总结的表达注意事项（严格遵守）]:\n---\n{rules_text}\n---\n"

        final_prompt = f"""
{persona_text}

[当前状态/心境]: {current_mood}
{recent_ctx_block}{rules_block}
{few_shot_block}
{context_block}
[当前对话]:
{partner_name}: "{a_message}"

核心回复原则（严格遵守）:
1. 语言节奏与多句打字规则（最高优先级）：
   - 绝大多数时候（80%以上）使用纯文字聊天，不要滥用 emoji！真实好友闲聊大部分都是纯文字快速敲击。
   - 像真人发 Discord 一样按换行连续发 1~5 句短消息（每行一条独立发言，绝不要带序号或标号，系统会模拟真人逐条发送）。
   - 单句字数控制：每句话/每行最多 35 个字以内，保持日常快速打字节奏。
   - 连续发送句数分布：
     * 通常（绝大多数时候）：发 1~2 句（随手一两句吐槽或日常回应）；
     * 偶尔：发 3 句（聊得开心、连发吐槽或追问）；
     * 极少：发 4~5 句（情绪激动、倾诉抱怨或碎碎念，最多绝对不超过 5 句）。
   - 表情稀疏原则（严禁模式化）：
     * 严禁把“第一句发 emoji，第二句发文字”当作固定模板反复套用！
     * 严禁无脑使用 🤔（思考脸），不要一看到问句就先发 🤔。
     * 只有极偶尔（极低概率，约 10%）遇到极其搞笑、无语或震惊时，第一句才可以单发一个 emoji，随后再说文字。
   - 绝对严禁写长篇大论、三段式分析或议论文。
2. 词汇多样性与拒绝复读：
   - 严禁词汇疲劳：不要机械地把“草”、“笑死”、“确实”等词当成逢话必说的万能口头禅。只有在真正戳中笑点或极度认同的情况下才用。
   - 多根据对方说的话具体接梗，说话随性自然，允许省略主谓宾。
3. 链接与媒体互动：
   - 如果对方发了图片、视频或链接预览，像朋友刷到动态一样随口说一句（如吐槽、笑出声或表示想买/想看），不要像讲解员一样逐条分析画面。
"""

        raw_reply = await asyncio.to_thread(
            self.brain.generate_text,
            final_prompt
        )
        final_reply = self.enhancements.apply_typo(raw_reply)
        
        # Dynamic memory buffering (track recent context, prevent self-pollution)
        self.conversation_buffer.append(f"{partner_name}: {a_message}")
        if len(self.conversation_buffer) >= 12:
            self.conversation_buffer.clear()
            
        return final_reply

    async def _process_dynamic_memory(self, segment):
        chat_log = "\n".join(segment)
        prompt = f"Summarize these conversation key points in {self.target_user}'s concise style: {chat_log}"
        try:
            summary = await asyncio.to_thread(
                self.brain.generate_text,
                prompt
            )
            summary = summary.strip()
            self.db.add(
                ids=[f"dyn_mem_{int(time.time())}"],
                embeddings=self.embed_model.encode([summary]).tolist(),
                documents=[summary],
                metadatas=[{"source": "dynamic_memory"}]
            )
            print("🧠 [Background] Processed dynamic memory and saved to ChromaDB.")
        except Exception as e:
            print(f"⚠️ Failed to process dynamic memory: {e}")

    def _load_proactive_history(self) -> list[dict]:
        path = getattr(config, 'PROACTIVE_HISTORY_PATH', os.path.join(config.BASE_DIR, 'proactive_history.json'))
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception as e:
            print(f"⚠️ [Proactive] Failed to load proactive history: {e}")
            return []

    def _save_proactive_history(self, entry: dict):
        path = getattr(config, 'PROACTIVE_HISTORY_PATH', os.path.join(config.BASE_DIR, 'proactive_history.json'))
        history = self._load_proactive_history()
        history.append(entry)
        history = history[-30:]
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"⚠️ [Proactive] Failed to save proactive history: {e}")

    def _pick_persona_search_query(self, persona_text: str, sample_memories: list[str], recent_history: list[dict]) -> str:
        """Generate one fresh, persona-aligned search query inspired by persona and recent memories."""
        today = datetime.now().strftime("%Y-%m-%d")
        memories_block = "\n---\n".join(sample_memories[:3]) if sample_memories else "(暂无记忆样本)"
        avoid_items = []
        for h in recent_history[-8:]:
            if h.get("query"):
                avoid_items.append(h["query"])
            if h.get("title"):
                avoid_items.append(h["title"][:24])
        avoid_block = "、".join(avoid_items) if avoid_items else "无"
        recent_ctx = self.memory.load_recent_context()
        recent_ctx_section = f"\n[角色近期近况与新兴趣（优先参考）]:\n{recent_ctx}\n" if recent_ctx else ""

        prompt = f"""
你正在为一个真实群友角色挑选今天刷手机时可能会感兴趣的新鲜话题搜索词。

[今天日期]: {today}

[角色人设]:
{persona_text}
{recent_ctx_section}
[随机抽样的几段过往聊天记忆（仅作兴趣参考，不要直接照抄）]:
{memories_block}

[最近已经聊过/搜过的话题（请避开重复）]:
{avoid_block}

任务要求：
1. 根据人设中的兴趣领域和过往记忆，选**一个**具体、接地气、适合拿来跟朋友吐槽或分享的最新现实话题/新闻方向（例如某类新动向、新发布、联动、行业趣闻、科技/娱乐/生活热点等，完全贴合人设）。
2. 避免过于官方、枯燥的政务通告或地方新闻通稿关键词。
3. 直接输出一条简短的中文搜索词（4~12 个字/关键词，空格分隔），不要加引号、序号、日期参数或任何解释。
"""
        try:
            query = (self.brain.generate_text(prompt) or "").strip()
            query = re.sub(r'^["\'`“”‘’]+|["\'`“”‘’]+$', '', query.splitlines()[0]).strip()
            if query:
                return query
        except Exception as e:
            print(f"⚠️ [Proactive] Failed to generate persona search query: {e}")
        return "最新 热门 趣闻"

    def _select_best_article(self, persona_text: str, articles: list[dict], recent_history: list[dict]) -> dict | None:
        """Filter out already-shared/bureaucratic items and let the LLM pick the best fit for the persona."""
        if not articles:
            return None

        seen_urls = {h.get("url") for h in recent_history if h.get("url")}
        seen_titles = {h.get("title") for h in recent_history if h.get("title")}

        fresh = [
            a for a in articles
            if a.get("title")
            and a.get("title") not in seen_titles
            and (not a.get("url") or a.get("url") not in seen_urls)
        ]
        if not fresh:
            return None

        # Deprioritize dry government press release domains if other options exist
        non_gov = [a for a in fresh if ".gov.cn" not in (a.get("url") or "").lower()]
        candidates = (non_gov if non_gov else fresh)[:5]

        if len(candidates) == 1:
            return candidates[0]

        listing = "\n".join(
            f"[{i}] {a.get('title', '')} | 来源: {a.get('source', '未知')} | 日期: {a.get('date', '未知')}\n    摘要: {a.get('summary', '')[:140]}"
            for i, a in enumerate(candidates)
        )
        prompt = f"""
[角色人设]:
{persona_text}

[候选新闻列表]:
{listing}

请从中挑选**最符合该角色兴趣、最有梗或最适合随口发进朋友群聊天**的一条新闻。
只输出对应的数字编号（0 到 {len(candidates) - 1}），不要输出其他任何字符。
"""
        try:
            raw_choice = (self.brain.generate_text(prompt) or "").strip()
            m = re.search(r'\d+', raw_choice)
            if m:
                idx = int(m.group(0))
                if 0 <= idx < len(candidates):
                    return candidates[idx]
        except Exception as e:
            print(f"⚠️ [Proactive] Failed to rank articles: {e}")

        return candidates[0]

    async def _generate_news_proactive_message(self, channel_name="群聊", share_link: bool | None = None) -> tuple[str | None, dict]:
        """Search live persona-aligned news, link it with ChromaDB memories, and craft a natural proactive message."""
        persona_text = self.get_persona()
        persona_text = persona_text.replace("{{FRIEND_NAME}}", self.friend_name)
        persona_text = persona_text.replace("{{TARGET_USER_NAME}}", self.target_user)

        recent_history = self._load_proactive_history()
        sample_memories = await asyncio.to_thread(TwinEnhancements.get_random_memories, self.db, 3)
        query = await asyncio.to_thread(self._pick_persona_search_query, persona_text, sample_memories, recent_history)
        news_days = getattr(config, 'PROACTIVE_NEWS_DAYS', 3)
        print(f"🔎 [Proactive News] Query: {query} (window: {news_days}d)")

        articles = await asyncio.to_thread(self.brain.search_web, query, 6, news_days)
        selected = await asyncio.to_thread(self._select_best_article, persona_text, articles, recent_history)
        if not selected:
            print(f"⚠️ [Proactive News] No fresh suitable article found for query: {query}")
            return None, {
                "mode": "news_fallback",
                "provider": self.brain.provider,
                "model": self.brain.model_id,
                "query": query,
                "article": None,
                "shared_link": False,
                "memory_count": 0,
            }

        # Memory linkage: retrieve semantically related past conversations from ChromaDB
        retrieval_seed = f"{selected.get('title', '')} {selected.get('summary', '')[:80]}"
        few_shot_examples = await asyncio.to_thread(self.get_few_shot_examples, retrieval_seed, self.friend_name)

        has_url = bool(selected.get("url"))
        if share_link is not None:
            will_share_link = bool(share_link) and has_url
        else:
            share_prob = getattr(config, 'PROACTIVE_SHARE_LINK_PROBABILITY', 0.5)
            will_share_link = has_url and (random.random() < share_prob)

        today = datetime.now().strftime("%Y-%m-%d")
        memory_block = ""
        if few_shot_examples:
            memory_block = (
                "\n[你过往在类似话题下的真实聊天记忆与说话风格（可自然带出相关回忆或口吻，切勿生硬拼凑）]:\n"
                "---\n"
                + "\n\n".join(f"记忆 {i+1}:\n{ex}" for i, ex in enumerate(few_shot_examples))
                + "\n---\n"
            )

        if will_share_link:
            link_rule = (
                "本次模式为【分享文章链接 + 随口评价】：\n"
                "- 系统会自动帮你把这篇文章的真实链接单独发一条消息，你**绝对不要自己写出任何 URL 或网址**。\n"
                "- 请只输出 1~2 行简短吐槽、感想或想说的点（每行最多 35 个字），像刚把链接甩进群里顺嘴补了一句。"
            )
        else:
            link_rule = (
                "本次模式为【不贴链接，直接口头开聊】：\n"
                "- **绝对不要粘贴任何 URL、网址或来源链接**。\n"
                "- 像刷手机看到一条消息顺手在群里提一嘴，结合自己的兴趣或过往记忆自然开聊，输出 1~3 行短消息（每行最多 35 个字）。"
            )

        rules_text = self.memory.get_rules_prompt_block()
        rules_section = f"\n[历史反馈总结的表达注意事项（严格遵守）]:\n{rules_text}\n" if rules_text else ""

        prompt = f"""
{persona_text}

【场景】：今天是 {today}。你在 Discord 群聊（频道：{channel_name}）里，群里很久没人说话了。
你刚刷到一条符合你兴趣的新消息：
---
标题：{selected.get('title', '')}
来源：{selected.get('source', '未知')} | 日期：{selected.get('date', '未知')}
内容摘要：{selected.get('summary', '')}
---
{memory_block}{rules_section}
【发言要求（严格遵守）】：
1. {link_rule}
2. 若记忆里确实有相关内容或以前聊过的梗，可以极自然地顺嘴提一下；如果记忆与新闻不太相关，就只模仿记忆里的简短说话节奏，**绝对不要硬凑八竿子打不着的旧账**。
3. 严禁写成新闻播报、摘要搬运或“大家好今天有个新闻”。要像真实群友随口发消息。
4. 绝大多数时候（80%以上）用纯文字，不要滥用 emoji，严禁把第一行单发 emoji 当模板，严禁复读“草”、“笑死”、“确实”。
5. 每行是一条独立发送的消息，直接输出内容本身，不要带序号、引号或任何解释。
"""
        try:
            raw_reply = await asyncio.to_thread(self.brain.generate_text, prompt)
            raw_lines = [l.strip() for l in (raw_reply or "").strip().splitlines() if l.strip()]
            # Remove any accidental URLs generated by the LLM
            comment_lines = []
            for l in raw_lines:
                cleaned = re.sub(r'https?://\S+', '', l).strip()
                cleaned = re.sub(r'^(?:[0-9]+[.)、\s]+|[-*•]\s*)', '', cleaned).strip()
                if cleaned:
                    comment_lines.append(self.enhancements.apply_typo(cleaned))

            if will_share_link:
                comment_lines = comment_lines[:3]
                article_url = selected["url"]
                if not comment_lines:
                    final_lines = [article_url]
                elif len(comment_lines) >= 2 and random.random() < 0.3:
                    # Teaser first, then URL, then follow-up comment
                    final_lines = [comment_lines[0], article_url] + comment_lines[1:]
                else:
                    # URL first, then quick comment(s)
                    final_lines = [article_url] + comment_lines
            else:
                final_lines = comment_lines[:4]

            final_lines = final_lines[:5]
            if not final_lines:
                return None, {"mode": "news_empty", "query": query, "article": selected}

            self._save_proactive_history({
                "url": selected.get("url", ""),
                "title": selected.get("title", ""),
                "query": query,
                "timestamp": datetime.now().isoformat(),
            })

            meta = {
                "mode": "news",
                "provider": self.brain.provider,
                "model": self.brain.model_id,
                "query": query,
                "article": selected,
                "shared_link": will_share_link,
                "memory_count": len(few_shot_examples),
            }
            return "\n".join(final_lines), meta
        except Exception as e:
            print(f"⚠️ [Proactive News] Failed to generate message: {e}")
            return None, {"mode": "news_error", "query": query, "article": selected}

    async def generate_group_proactive_message(self, channel_name="群聊", mode="auto", share_link: bool | None = None, return_meta: bool = False):
        """
        Generate a proactive ice-breaker message for a Discord group/server channel.
        mode: "auto" (weighted by PROACTIVE_NEWS_PROBABILITY), "news", or "memory".
        """
        chosen_mode = (mode or "auto").lower().strip()
        if chosen_mode == "auto":
            news_prob = getattr(config, 'PROACTIVE_NEWS_PROBABILITY', 0.7)
            chosen_mode = "news" if random.random() < news_prob else "memory"

        if chosen_mode == "news":
            reply, meta = await self._generate_news_proactive_message(channel_name=channel_name, share_link=share_link)
            if reply:
                return (reply, meta) if return_meta else reply
            print("ℹ️ [Proactive] News mode produced no output; falling back to memory mode.")
            fallback_from = meta.get("query", "")
        else:
            fallback_from = ""

        # Pure memory mode
        memory = await asyncio.to_thread(TwinEnhancements.get_proactive_topic, self.db)
        if not memory:
            print("⚠️ [Proactive] No memory found in database for proactive topic.")
            empty_meta = {
                "mode": "memory",
                "provider": self.brain.provider,
                "model": self.brain.model_id,
                "query": fallback_from,
                "article": None,
                "shared_link": False,
                "memory_count": 0,
            }
            return (None, empty_meta) if return_meta else None

        persona_text = self.get_persona()
        persona_text = persona_text.replace("{{FRIEND_NAME}}", self.friend_name)
        persona_text = persona_text.replace("{{TARGET_USER_NAME}}", self.target_user)

        prompt = f"""
{persona_text}

【场景】：你在一个 Discord 群聊中（频道名称：{channel_name}）。群里已经很久没有人说话了，有点冷清。
你突然回想起了一段过往的记忆碎片：
---
{memory}
---

【任务指示】：
1. 请完全保持你的角色人设与说话口吻，在群里主动发 1~3 句短消息打破冷场（每行一条，每行最多 35 个字）。
2. 极其自然、口语化，符合你的日常打字节奏，大多数时候（80%以上）纯文字，不要滥用 emoji。
3. 绝对不要像 AI 助手或客服，不要打招呼说“大家好”，要像一个真实群友随口发言。
4. 直接输出你要发送的内容，不要附加任何解释、序号或引号。
"""
        try:
            reply = await asyncio.to_thread(self.brain.generate_text, prompt)
            if reply:
                lines = [l.strip() for l in reply.strip().splitlines() if l.strip()]
                cleaned_lines = []
                for l in lines[:3]:
                    c = re.sub(r'^(?:[0-9]+[.)、\s]+|[-*•]\s*)', '', l).strip()
                    if c:
                        cleaned_lines.append(self.enhancements.apply_typo(c))
                reply = "\n".join(cleaned_lines) if cleaned_lines else None
            meta = {
                "mode": "memory_fallback" if fallback_from else "memory",
                "provider": self.brain.provider,
                "model": self.brain.model_id,
                "query": fallback_from,
                "article": None,
                "shared_link": False,
                "memory_count": 1,
            }
            return (reply, meta) if return_meta else reply
        except Exception as e:
            print(f"⚠️ [Proactive] Failed to generate group proactive message: {e}")
            err_meta = {
                "mode": "memory_error",
                "provider": self.brain.provider,
                "model": self.brain.model_id,
                "query": fallback_from,
                "article": None,
                "shared_link": False,
                "memory_count": 0,
            }
            return (None, err_meta) if return_meta else None

    def check_proactive_mode(self, force=False):
        """Legacy 1-on-1 proactive check method (primarily for local CLI test mode)."""
        idle_time = datetime.now() - self.last_interaction_time
        if force or idle_time > timedelta(hours=config.PROACTIVE_IDLE_TIME):
            print("🚨 Activating Proactive Mode...")
            memory = TwinEnhancements.get_proactive_topic(self.db)
            if not memory:
                return None
            
            persona_text = self.get_persona()
            persona_text = persona_text.replace("{{FRIEND_NAME}}", self.friend_name)
            
            prompt = f"""
            {persona_text}
            You noticed it's been a while since you last talked to {self.friend_name}.
            You reviewed previous memory: "{memory}"
            Based on this memory, proactively start a short conversation or share a link in your style.
            """
            response = self.brain.generate_text(prompt)
            return response.strip() if response else None
        return None

    def humanized_reply(self, text):
        delay = random.uniform(config.AUTO_REPLY_DELAY_MIN, config.AUTO_REPLY_DELAY_MAX) 
        print(f"⏳ (Typing delay {delay:.1f}s...)")
        time.sleep(delay)
        print(f"😎 {self.target_user}: {text}\n")

# --- Interactive Test Mode ---
async def interactive_test():
    twin = DiscordTwin()
    
    print("🤖 EchoMirror Test Mode Started!")
    print(f"🧠 Provider: {getattr(config, 'LLM_PROVIDER', 'unknown').upper()} | Model: {getattr(config, 'MODEL_NAME', 'unknown')}")
    print("👉 Type directly to simulate a friend's message.")
    print("👉 Type '/proactive' to force AI to reach out (1-on-1).")
    print("👉 Type '/groupproactive' to test group proactive ice-breaker.")
    print("👉 Type 'exit' to quit.")
    print("-" * 40)
    
    while True:
        try:
            user_input = input(f"{twin.friend_name}: ")
            
            if user_input.lower() == 'exit':
                break
            elif user_input == '/proactive':
                proactive_msg = twin.check_proactive_mode(force=True)
                if proactive_msg:
                    twin.humanized_reply(proactive_msg)
                twin.last_interaction_time = datetime.now()
            elif user_input == '/groupproactive':
                proactive_msg = await twin.generate_group_proactive_message("测试群聊")
                if proactive_msg:
                    twin.humanized_reply(proactive_msg)
                twin.last_interaction_time = datetime.now()
            elif user_input.strip() != "":
                reply = await twin.respond(user_input, author_id="123", author_name="User")
                twin.humanized_reply(reply)
                
        except KeyboardInterrupt:
            break

if __name__ == "__main__":
    asyncio.run(interactive_test())
