import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .embedder import Embedder
from .security import AdmissionControl
from .stores import create_store, redact_dsn
from .stores.base import MemoryStore
from .vault import VaultManager
from .consolidation import ConsolidationEngine
from .prospective import ProspectiveMemory

# Stdio stream protection
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("gomaa-core")


class SecurityCheckError(ValueError):
    pass


def _neutralize_control_tokens(text: str) -> str:
    """
    Neutralize LLM prompt injection control tokens in prose while preserving
    exact text inside markdown code blocks (``` ... ```) and inline code (`...`).
    """
    if not text:
        return ""

    tokens_to_neutralize = [
        (r"<\|im_start\|>", "<\u200b|im_start|\u200b>"),
        (r"<\|system\|>", "<\u200b|system|\u200b>"),
        (r"<\|user\|>", "<\u200b|user|\u200b>"),
        (r"<\|assistant\|>", "<\u200b|assistant|\u200b>"),
        (r"\[INST\]", "[\u200bINST\u200b]"),
        (r"\[/INST\]", "[\u200b/INST\u200b]"),
        (r"<<SYS>>", "<\u200b<SYS>\u200b>"),
        (r"<</SYS>>", "<\u200b</SYS>\u200b>"),
    ]

    parts = re.split(r"(```[\s\S]*?```|`[^`]*?`)", text)
    processed = []
    for part in parts:
        if part.startswith("`"):
            # Inside code block -> preserve verbatim
            processed.append(part)
        else:
            # Prose text -> neutralize control markers
            cur = part
            for pat, repl in tokens_to_neutralize:
                cur = re.sub(pat, repl, cur, flags=re.IGNORECASE)
            processed.append(cur)
    return "".join(processed)


def _same_note(a: str, b: str) -> bool:
    """Same note, allowing whitespace drift between vault and store."""
    def norm(t: str) -> str:
        return " ".join((t or "").split())
    return norm(a) == norm(b) or norm(a).startswith(norm(b)[:200]) or norm(b).startswith(norm(a)[:200])


class UnifiedMemorySystem:
    def __init__(
        self,
        vault_path: Optional[str] = None,
        dsn: Optional[str] = None,
        shared_dsn: Optional[str] = None,
        auto_sync: bool = False,
        agent_name: Optional[str] = None,
    ):
        self.vault_path = os.path.expanduser(vault_path or os.environ.get("MEMORY_VAULT_PATH", "~/.gomaa/vault"))
        self.agent_name = agent_name or os.environ.get("MEMORY_AGENT_NAME", "local-agent")
        self.vault = VaultManager(self.vault_path)
        self.embedder = Embedder()
        self.security = AdmissionControl()
        self.db: MemoryStore = create_store(dsn)

        # Optional shared cross-agent memory store
        self.shared_dsn = shared_dsn or os.environ.get("MEMORY_SHARED_DSN")
        self.shared_db: Optional[MemoryStore] = create_store(self.shared_dsn) if self.shared_dsn else None
        if self.shared_db:
            logger.info(f"UnifiedMemorySystem: Connected to shared fleet memory at {redact_dsn(self.shared_dsn)}")

        # Biological sleep consolidation engine & prospective memory
        self.consolidation_engine = ConsolidationEngine(self.db, self.vault, self.embedder, shared_db=self.shared_db)
        self.prospective = ProspectiveMemory(self.db)

        if auto_sync:
            self.sync_vault_to_db()

    def sync_vault_to_db(self) -> Dict[str, int]:
        """Index every markdown file in the vault.

        Two bugs fixed here:
          * the old version called read_note(f.stem), which resolves a path under
            general/general — every note in a scoped wing/room was silently skipped;
          * it used the filename stem as the title, so any title the sanitiser
            rewrote ("v4.0.0" -> "v400") was indexed under a second identity.
        Titles now come from frontmatter, and the file's own path is read directly.
        """
        files = self.vault.list_notes()
        count = 0
        skipped = 0
        # A file indexed without a vector is keyword-only: invisible to semantic
        # and PPR retrieval. Embed only the rows that have none, so a steady-state
        # sync stays cheap.
        have = {}
        stored = {}   # title -> [(wing, room, content)]
        try:
            for row in self.db.list_notes(limit=100000, status=None):
                key = (row["title"], row.get("wing"), row.get("room"))
                have[key] = bool(row.get("has_embedding"))
                stored.setdefault(row["title"], []).append(
                    (row.get("wing"), row.get("room"), row.get("content") or "")
                )
        except NotImplementedError:
            have = {}
        for f in files:
            try:
                note = self.vault.read_note_path(f)
                if not note:
                    skipped += 1
                    continue
                raw = note.get("content", "")
                wing = note.get("wing", "general")
                room = note.get("room", "general")
                # A file at the vault root has no wing/room in its path. Adopt an
                # existing scope only when it is demonstrably the SAME note — the
                # stored body matches. Adopting on title alone silently collapsed
                # two different notes onto one row and discarded one body.
                if (wing, room) == ("general", "general"):
                    candidates = stored.get(note["title"], [])
                    if len(candidates) == 1:
                        c_wing, c_room, c_content = candidates[0]
                        if _same_note(c_content, raw):
                            wing, room = c_wing, c_room
                        else:
                            logger.warning(
                                "sync: %r already exists in %s/%s with different content; "
                                "indexing the root-level file separately",
                                note["title"], c_wing, c_room,
                            )
                embedding = None
                if not have.get((note["title"], wing, room)):
                    try:
                        embedding = self.embedder.embed_documents([f"{note['title']} {raw[:2000]}"])[0]
                    except Exception as e:  # embedding must not block indexing
                        logger.warning("sync: embedding failed for %r: %s", note["title"], e)
                note_id = self.db.upsert_note(
                    title=note["title"],
                    content=raw,
                    tags=note.get("frontmatter", {}).get("tags") or [],
                    vault_path=str(self.vault.vault_path),
                    wing=wing,
                    room=room,
                    origin_agent=self.agent_name,
                    preserve_lifecycle=True,
                    embedding=embedding,
                    embedder_id=getattr(self.embedder, "embedder_id", None) if embedding else None,
                )
                links = self.vault.extract_wiki_links(raw)
                self.db.update_links(note_id, links)
                count += 1
            except Exception as e:
                skipped += 1
                logger.error(f"Error syncing {f}: {e}")
        return {"synced": count, "skipped": skipped}

    def forget(
        self,
        title: str,
        wing: str = "general",
        room: str = "general",
        delete_vault_file: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Remove a memory from the store *and* the vault.

        Deletion has to reach both halves or the next sync resurrects the note:
        delete_note alone leaves the markdown file, and the file is what sync
        reads. Files are matched by frontmatter title, not by filename, because
        the on-disk name is a sanitised version of the title.
        """
        scope = {"wing": wing, "room": room}
        matches = []
        for f in self.vault.list_notes():
            note = self.vault.read_note_path(f)
            if not note or note.get("title") != title:
                continue
            if (note.get("wing"), note.get("room")) == (wing, room):
                matches.append(f)

        row = None
        for r in self.db.search_keyword(title, top_k=50):
            if r.get("title") == title and (r.get("wing"), r.get("room")) == (wing, room):
                row = r
                break

        # Copies of the same note in another scope (typically a legacy root-level
        # file) are re-indexed by the next sync and resurrect it. Delete the ones
        # whose body matches; leave genuinely different notes alone and say so.
        copies, conflicts = [], []
        if row is not None:
            for f in self.vault.list_notes():
                note = self.vault.read_note_path(f)
                if not note or note.get("title") != title:
                    continue
                if (note.get("wing"), note.get("room")) == (wing, room):
                    continue
                if _same_note(note.get("content") or "", row.get("content") or ""):
                    copies.append(f)
                else:
                    conflicts.append(f)

        result = {
            "title": title,
            "scope": scope,
            "db_row_found": row is not None,
            "vault_files": [str(p) for p in matches],
            "duplicate_copies": [str(p) for p in copies],
            "conflicting_copies": [str(p) for p in conflicts],
            "db_deleted": False,
            "files_deleted": [],
            "dry_run": dry_run,
        }
        if dry_run:
            return result

        result["db_deleted"] = bool(self.db.delete_note(title, wing=wing, room=room))
        if delete_vault_file:
            for p in matches + copies:
                try:
                    p.unlink()
                    result["files_deleted"].append(str(p))
                except OSError as e:
                    logger.error("forget: could not delete %s: %s", p, e)
        return result

    def _sanitize_for_shared(self, content: str) -> None:
        """Strict regex security guard to prevent private keys, auth tokens, or credentials from leaking to shared_db."""
        patterns = [
            r"-----BEGIN (RSA|OPENSSH|PGP|PRIVATE|EC|DSA) KEY-----",
            r"(eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,})",  # JWT
            r"(ghp_[a-zA-Z0-9]{36}|gho_[a-zA-Z0-9]{36}|github_pat_[a-zA-Z0-9_]{40,})",  # GitHub Tokens
            r"(sk-ant-api\d\d-[a-zA-Z0-9_\-]{50,}|sk-ant-[a-zA-Z0-9_\-]{20,})",  # Anthropic Claude API Keys
            r"(AIza[0-9A-Za-z_\-]{30,35})",  # Google Gemini / Cloud API Keys
            r"(hf_[a-zA-Z0-9]{34})",  # HuggingFace Hub Tokens
            r"(sk-[a-zA-Z0-9]{32,}|sk-proj-[a-zA-Z0-9_\-]{40,})",  # OpenAI API Keys
            r"(xox[baprs]-[a-zA-Z0-9\-]{10,})",  # Slack Tokens
            r"(AKIA[0-9A-Z]{16})",  # AWS Access Key ID
        ]
        for p in patterns:
            if re.search(p, content):
                raise SecurityCheckError(
                    "Security Violation: Payload contains private credentials/tokens; publishing to shared memory blocked."
                )

    def remember(
        self,
        title: str,
        content: str,
        tags: Optional[List[str]] = None,
        note_type: str = "concept",
        salience: float = 0.5,
        wing: str = "general",
        room: str = "general",
        pinned: bool = False,
    ) -> Dict[str, Any]:
        if tags is None:
            tags = []
        elif isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        else:
            tags = list(tags)

        if pinned:
            if "pinned" not in tags:
                tags.append("pinned")
            salience = max(salience, 1.0)

        # Code-block-aware injection neutralization
        safe_content = _neutralize_control_tokens(content)

        is_valid, msg = self.security.validate(title, safe_content, tags)
        if not is_valid:
            logger.warning(f"Admission control rejected note [{title}]: {msg}")
            return {"success": False, "error": msg}

        emb = self.embedder.embed_query(f"{title} {safe_content}")
        wiki_links = self.vault.extract_wiki_links(safe_content)

        # 0. Cache existing file content if updating an existing note
        from gomaa.vault import get_safe_note_path

        existing_raw: Optional[str] = None
        try:
            target_path = get_safe_note_path(self.vault.vault_path, wing=wing, room=room, title=title)
            if target_path.exists():
                existing_raw = target_path.read_text(encoding="utf-8")
        except Exception:
            existing_raw = None

        # 1. Write to physical Markdown vault first (atomic write)
        try:
            written_path = self.vault.write_note(
                title=title,
                content=safe_content,
                tags=tags,
                note_type=note_type,
                status="active",
                salience=salience,
                links=wiki_links,
                wing=wing,
                room=room,
            )
        except Exception as e:
            logger.error(f"Failed writing note [{title}] to vault: {e}")
            return {"success": False, "error": f"Vault write failed: {e}"}

        # 2. Commit to database with rollback protection
        try:
            note_id = self.db.upsert_note(
                title=title,
                content=safe_content,
                tags=tags,
                note_type=note_type,
                status="active",
                salience=salience,
                embedding=emb,
                embedder_id=getattr(self.embedder, "embedder_id", None),
                vault_path=str(self.vault.vault_path),
                wing=wing,
                room=room,
                origin_agent=self.agent_name,
            )
            self.db.update_links(note_id, wiki_links)
            self.db.log_timeline(
                action="remember",
                note_title=title,
                summary=f"wing={wing} room={room} salience={salience:.2f} origin={self.agent_name}",
            )
            return {"success": True, "note_id": note_id, "title": title}
        except Exception as e:
            logger.error(f"Database upsert failed for note [{title}]: {e}; rolling back vault file.")
            try:
                if written_path.exists():
                    if existing_raw is not None:
                        written_path.write_text(existing_raw, encoding="utf-8")
                        logger.info(f"Restored previous vault note content for [{title}] on DB failure.")
                    else:
                        written_path.unlink()
            except Exception as cleanup_err:
                logger.warning(f"Failed to handle vault file rollback: {cleanup_err}")
            return {"success": False, "error": f"Database write failed: {e}"}

    def publish_shared(
        self,
        title: str,
        content: str,
        tags: Optional[List[str]] = None,
        wing: str = "shared",
        room: str = "general",
    ) -> Dict[str, Any]:
        """Publish a curated note to the cross-agent shared fleet memory with security sanitization."""
        if not self.shared_db:
            return {"success": False, "error": "Shared fleet database (MEMORY_SHARED_DSN) is not configured."}

        if tags is None:
            tags = []
        elif isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        else:
            tags = list(tags)

        if "shared" not in tags:
            tags.append("shared")

        try:
            self._sanitize_for_shared(content)
        except SecurityCheckError as e:
            return {"success": False, "error": str(e)}

        safe_content = _neutralize_control_tokens(content)
        is_valid, msg = self.security.validate(title, safe_content, tags)
        if not is_valid:
            return {"success": False, "error": msg}

        emb = self.embedder.embed_query(f"{title} {safe_content}")

        try:
            note_id = self.shared_db.upsert_note(
                title=title,
                content=safe_content,
                tags=tags,
                note_type="shared_policy",
                status="active",
                salience=0.8,
                embedding=emb,
                embedder_id=getattr(self.embedder, "embedder_id", None),
                vault_path="shared",
                wing=wing,
                room=room,
                origin_agent=self.agent_name,
            )

            self.db.log_timeline(
                action="publish_shared",
                note_title=title,
                summary=f"published to shared_db (wing={wing}, room={room})",
            )

            return {"success": True, "note_id": note_id, "title": title, "scope": "shared"}
        except Exception as e:
            logger.error(f"Failed publishing note [{title}] to shared database: {e}")
            return {"success": False, "error": f"Shared database write failed: {e}"}

    def recall(
        self,
        query: str,
        mode: str = "hybrid",
        top_k: int = 5,
        filters: Optional[Dict] = None,
        scope: Optional[Dict] = None,
        include_shared: bool = True,
    ) -> List[Dict]:
        emb = self.embedder.embed_query(query)

        # 1. Query Private Store
        if mode == "semantic":
            private_results = self.db.search_semantic(
                emb, top_k, filters, scope=scope, embedder_id=getattr(self.embedder, "embedder_id", None)
            )
        elif mode == "keyword":
            private_results = self.db.search_keyword(query, top_k, scope=scope)
        elif mode == "graph":
            private_results = self.db.search_graph(query, top_k=top_k, scope=scope)
        elif mode == "associative_ppr" and hasattr(self.db, "search_associative_ppr"):
            private_results = self.db.search_associative_ppr(
                query_embedding=emb, top_k=top_k, scope=scope,
                embedder_id=getattr(self.embedder, 'embedder_id', None))
        elif mode == "procedural" and hasattr(self.db, "search_playbooks"):
            raw_pbs = self.db.search_playbooks(query_embedding=emb, limit=top_k)
            private_results = [
                {
                    "id": p.get("id"),
                    "title": f"Playbook: {p.get('skill_name')}",
                    "content": f"Description: {p.get('description')}\nPreconditions: {p.get('preconditions')}\nSequence: {p.get('tool_sequence')}\nRecovery: {p.get('error_recovery')}",
                    "tags": ["playbook", p.get("domain", "general")],
                    "score": float(p.get("score") or p.get("bayesian_success_rate") or 0.0),
                    "wing": "procedural",
                    "room": p.get("domain", "general"),
                }
                for p in raw_pbs
            ]
        elif mode == "episodic" and hasattr(self.db, "get_episodic_events"):
            raw_eps = self.db.get_episodic_events(limit=top_k)
            private_results = [
                {
                    "id": e.get("id"),
                    "title": f"Episodic Event #{e.get('id')} [{e.get('event_type')}]",
                    "content": f"Stimulus: {e.get('stimulus')}\nResponse: {e.get('response')}\nStatus: {e.get('outcome_status')}",
                    "tags": ["episodic", e.get("event_type", "dialogue")],
                    "score": float(e.get("surprise_factor") or 0.5),
                    "wing": "episodic",
                    "room": e.get("session_id", "general"),
                }
                for e in raw_eps
            ]
        else:
            private_results = self.db.hybrid_search(query, emb, top_k, scope=scope,
                                      embedder_id=getattr(self.embedder, 'embedder_id', None))

        for r in private_results:
            r["source_store"] = "private"

        # 2. Fail-Soft Query to Shared Store
        shared_results = []
        if self.shared_db and include_shared:
            try:
                if mode == "keyword":
                    shared_results = self.shared_db.search_keyword(query, top_k, scope=scope)
                elif mode == "semantic":
                    shared_results = self.shared_db.search_semantic(
                        emb, top_k, filters, scope=scope,
                        embedder_id=getattr(self.embedder, 'embedder_id', None))
                elif mode == "graph":
                    shared_results = self.shared_db.search_graph(query, top_k=top_k, scope=scope)
                elif mode == "associative_ppr" and hasattr(self.shared_db, "search_associative_ppr"):
                    shared_results = self.shared_db.search_associative_ppr(
                        query_embedding=emb, top_k=top_k, scope=scope,
                        embedder_id=getattr(self.embedder, 'embedder_id', None))
                elif mode == "procedural" and hasattr(self.shared_db, "search_playbooks"):
                    raw_pbs = self.shared_db.search_playbooks(query_embedding=emb, limit=top_k)
                    shared_results = [
                        {
                            "id": p.get("id"),
                            "title": f"Playbook: {p.get('skill_name')}",
                            "content": f"Description: {p.get('description')}\nPreconditions: {p.get('preconditions')}\nSequence: {p.get('tool_sequence')}\nRecovery: {p.get('error_recovery')}",
                            "tags": ["playbook", p.get("domain", "general"), "shared"],
                            "score": float(p.get("score") or p.get("bayesian_success_rate") or 0.0),
                            "wing": "procedural",
                            "room": p.get("domain", "general"),
                        }
                        for p in raw_pbs
                    ]
                else:
                    shared_results = self.shared_db.hybrid_search(
                        query, emb, top_k, scope=scope,
                        embedder_id=getattr(self.embedder, "embedder_id", None),
                    )
                for r in shared_results:
                    r["source_store"] = "shared"
            except Exception as e:
                logger.warning(f"Shared memory recall failed softly ({e}); continuing with private memories.")

        self.db.log_timeline(
            action="recall", query=query, summary=f"mode={mode} scope={scope} shared={len(shared_results)}"
        )

        merged_dict: Dict[str, Dict] = {}
        for r in private_results:
            merged_dict[r["title"]] = r
        for r in shared_results:
            if r["title"] not in merged_dict:
                merged_dict[r["title"]] = r

        # Sort merged results by relevance (rrf_score or score) so high-value shared memories rank properly
        sorted_results = sorted(
            merged_dict.values(), key=lambda x: float(x.get("rrf_score") or x.get("score") or 0.0), reverse=True
        )
        results = sorted_results[:top_k]

        # Enclose memory content in structured XML context tags with tag escaping
        for r in results:
            content_raw = r.get("content", "")
            safe_text = content_raw.replace("</recalled_memory_context>", "<\\/recalled_memory_context>").replace(
                "<recalled_memory_context", "<\\recalled_memory_context"
            )
            r["formatted_context"] = (
                f'<recalled_memory_context id="{r.get("id")}" title="{r.get("title")}" '
                f'wing="{r.get("wing", "general")}" room="{r.get("room", "general")}" '
                f'source="{r.get("source_store", "private")}">\n'
                f"{safe_text}\n"
                f"</recalled_memory_context>"
            )

        return results

    def assemble_context(
        self,
        query: str,
        max_tokens: int = 2000,
        top_k: int = 10,
        scope: Optional[Dict] = None,
        mode: str = "hybrid",
        include_shared: bool = True,
    ) -> Dict[str, Any]:
        """
        Retrieve, deduplicate, rank, and assemble top memories into a token-budgeted XML prompt block.
        Token estimation: standard heuristic of ~4 characters per token.
        """
        candidates = self.recall(
            query=query,
            mode=mode,
            top_k=top_k,
            scope=scope,
            include_shared=include_shared,
        )

        char_budget = max_tokens * 4
        current_chars = 0
        packed_notes = []
        context_blocks = []

        for note in candidates:
            title = note.get("title", "")
            content = note.get("content", "")
            tags = note.get("tags", [])
            wing = note.get("wing", "general")
            room = note.get("room", "general")
            salience = note.get("salience", 0.5)
            source = note.get("source_store", "private")

            tags_str = ", ".join(tags) if isinstance(tags, list) else str(tags)
            safe_content = content.replace("</recalled_memory>", "<\\/recalled_memory>").replace(
                "<recalled_memory", "<\\recalled_memory"
            )

            block = (
                f'<recalled_memory title="{title}" wing="{wing}" room="{room}" salience="{salience:.2f}" source="{source}" tags="{tags_str}">\n'
                f"{safe_content}\n"
                f"</recalled_memory>"
            )

            block_chars = len(block) + 2
            remaining = char_budget - current_chars
            if block_chars > remaining:
                if not packed_notes:
                    # The first hit alone exceeds the whole budget. Keep the
                    # wrapper intact and cut the content: a small budget should
                    # return a short excerpt, not nothing and not a 125x overrun.
                    head = block[: block.index(">\n") + 2]
                    tail = "\n[truncated]\n</recalled_memory>"
                    room_for = remaining - len(head) - len(tail) - 2
                    if room_for > 20:
                        block = head + safe_content[:room_for].rstrip() + tail
                        block_chars = len(block) + 2
                    else:
                        break
                else:
                    break

            packed_notes.append(note)
            context_blocks.append(block)
            current_chars += block_chars

        if context_blocks:
            context_text = "<memory_context>\n" + "\n".join(context_blocks) + "\n</memory_context>"
        else:
            context_text = "<memory_context>\n<!-- No matching memories found within budget -->\n</memory_context>"

        estimated_tokens = max(1, len(context_text) // 4)

        return {
            "context_text": context_text,
            "estimated_tokens": estimated_tokens,
            "max_tokens": max_tokens,
            "notes_included": len(packed_notes),
            "notes": [
                {
                    "title": n.get("title"),
                    "wing": n.get("wing"),
                    "room": n.get("room"),
                    "salience": n.get("salience"),
                    "source": n.get("source_store"),
                }
                for n in packed_notes
            ],
        }

    def ingest_session(self, transcript: str, wing: str = "general", room: str = "sessions") -> Dict[str, Any]:
        """
        Ingest a full conversation transcript verbatim along turn boundaries,
        applying linear sequence sliding-window chunking for turns > 1,500 chars.
        """
        if not transcript or not transcript.strip():
            return {"success": False, "error": "Empty transcript provided."}

        turns = self._split_transcript_turns(transcript)
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d--%H%M%S")
        ingested_count = 0

        for idx, turn in enumerate(turns, 1):
            if len(turn) > 1500:
                chunks = self._chunk_text(turn, max_chars=1500, overlap=200)
                for c_idx, chunk in enumerate(chunks, 1):
                    title = f"Session {timestamp} Turn {idx:02d} Part {c_idx:02d}"
                    next_link = (
                        f"\n\n[[Session {timestamp} Turn {idx:02d} Part {c_idx + 1:02d}]]"
                        if c_idx < len(chunks)
                        else ""
                    )
                    res = self.remember(
                        title=title,
                        content=chunk + next_link,
                        tags=["session", "transcript", "chunk"],
                        note_type="session",
                        salience=0.3,
                        wing=wing,
                        room=room,
                    )
                    if res.get("success"):
                        ingested_count += 1
            else:
                title = f"Session {timestamp} Turn {idx:02d}"
                res = self.remember(
                    title=title,
                    content=turn,
                    tags=["session", "transcript"],
                    note_type="session",
                    salience=0.4,
                    wing=wing,
                    room=room,
                )
                if res.get("success"):
                    ingested_count += 1

        self.db.log_timeline(
            action="ingest_session",
            summary=f"ingested {ingested_count} units from {len(turns)} turns into wing={wing} room={room}",
        )

        return {
            "success": True,
            "turns_total": len(turns),
            "units_ingested": ingested_count,
            "wing": wing,
            "room": room,
        }

    def _chunk_text(self, text: str, max_chars: int = 1500, overlap: int = 200) -> List[str]:
        chunks = []
        start = 0
        while start < len(text):
            end = start + max_chars
            chunks.append(text[start:end])
            start += max_chars - overlap
        return chunks

    def _split_transcript_turns(self, transcript: str) -> List[str]:
        lines = transcript.splitlines()
        turns = []
        current_turn = []
        in_code_block = False

        turn_markers = re.compile(
            r"^(User|Assistant|Human|AI|System|### Turn|\*\*User\*\*|\*\*Assistant\*\*):", re.IGNORECASE
        )

        for line in lines:
            if line.strip().startswith("```"):
                in_code_block = not in_code_block

            if not in_code_block and turn_markers.match(line.strip()):
                if current_turn:
                    turns.append("\n".join(current_turn).strip())
                    current_turn = []

            current_turn.append(line)

        if current_turn:
            turns.append("\n".join(current_turn).strip())

        return [t for t in turns if t]

    def timeline(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self.db.get_timeline(limit=limit)

    def note_history(self, title: str, limit: int = 10) -> List[Dict[str, Any]]:
        return self.db.get_note_history(title=title, limit=limit)

    def remind_me(self, title: str, content: str, trigger_at: str, recurring: Optional[str] = None) -> Dict[str, Any]:
        """Schedule a future reminder through the prospective-memory engine.

        Returns success:False if the backend cannot actually schedule, so callers
        (e.g. the MCP `memory_remind_me` tool) never report a reminder that was
        silently dropped.
        """
        if getattr(self, "prospective", None) is None:
            self.db.log_timeline(
                action="remind", note_title=title, summary=f"trigger_at={trigger_at} recurring={recurring}"
            )
            return {"success": False, "error": "prospective memory engine is not initialized", "title": title}

        try:
            reminder_id = self.prospective.schedule(title, content, trigger_at, recurring)
        except Exception as e:
            logger.warning(f"Prospective schedule failed ({e}); reminder NOT scheduled.")
            self.db.log_timeline(
                action="remind",
                note_title=title,
                summary=f"FAILED trigger_at={trigger_at} recurring={recurring} err={e}",
            )
            return {
                "success": False,
                "error": f"Failed to schedule reminder: {e}",
                "title": title,
                "trigger_at": trigger_at,
                "recurring": recurring,
                "reminder_id": None,
            }

        self.db.log_timeline(
            action="remind", note_title=title, summary=f"trigger_at={trigger_at} recurring={recurring}"
        )
        return {
            "success": True,
            "title": title,
            "trigger_at": trigger_at,
            "recurring": recurring,
            "reminder_id": reminder_id,
        }

    def check_reminders(self, window_hours: int = 24) -> List[Dict[str, Any]]:
        """Return reminders due within the next N hours (if backend supports it)."""
        if getattr(self, "prospective", None) is None:
            return []
        try:
            return self.prospective.get_due(window_hours=window_hours)
        except Exception as e:
            logger.warning(f"check_reminders failed: {e}")
            return []

    def consolidate(self, decay_rate: float = 0.95, archive_threshold: float = 0.05) -> Dict[str, Any]:
        """Run temporal decay and link reconciliation, then engine-level consolidation.

        Prefers the ConsolidationEngine when available; always applies the
        store-level decay/reconcile so the behavior remains deterministic.
        """
        reconciled = self.db.reconcile_links()
        decay_res = self.db.apply_decay(decay_rate=decay_rate, archive_threshold=archive_threshold)
        self.db.log_timeline(
            action="consolidate",
            summary=f"reconciled_links={reconciled} decayed={decay_res.get('decayed', 0)} archived={decay_res.get('archived', 0)}",
        )
        engine_res: Dict[str, Any] = {}
        if getattr(self, "consolidation_engine", None) is not None:
            try:
                engine_res = self.consolidation_engine.run(decay_factor=decay_rate, archive_threshold=archive_threshold)
            except Exception as e:
                logger.warning(f"ConsolidationEngine run failed ({e}); store-level consolidation still applied.")
        return {"reconciled_links": reconciled, **decay_res, "engine": engine_res}

    def stats(self) -> Dict[str, Any]:
        return self.db.get_stats()

    def sleep(self, decay_rate: float = 0.95, archive_threshold: float = 0.05) -> Dict[str, Any]:
        """Trigger 3-phase biological sleep consolidation (SWS crystallization, REM replay, synaptic homeostasis)."""
        return self.consolidate(decay_rate=decay_rate, archive_threshold=archive_threshold)

    # ---------------- Quadrant Memory APIs ----------------

    def log_event(
        self,
        session_id: str,
        event_type: str,
        stimulus: str,
        response: str,
        turn_index: int = 1,
        origin_agent: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_args: Optional[Dict] = None,
        surprise_factor: float = 0.0,
        outcome_status: str = "success",
    ) -> Dict[str, Any]:
        """Log an episodic experiential event turn."""
        agent = origin_agent or self.agent_name
        return self.db.log_event(
            session_id=session_id,
            turn_index=turn_index,
            origin_agent=agent,
            event_type=event_type,
            stimulus=stimulus,
            response=response,
            outcome_status=outcome_status,
            surprise_factor=surprise_factor,
            tool_name=tool_name,
            tool_args=tool_args,
        )

    def upsert_playbook(
        self,
        skill_name: str,
        domain: str,
        description: str,
        preconditions: Optional[List[str]] = None,
        tool_sequence: Optional[List[Dict[str, Any]]] = None,
        error_recovery: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Store or update a procedural skill playbook."""
        emb = self.embedder.embed_query(f"{skill_name} {description}") if self.embedder else None
        return self.db.upsert_playbook(
            skill_name=skill_name,
            domain=domain,
            description=description,
            preconditions=preconditions or [],
            tool_sequence=tool_sequence or [],
            error_recovery=error_recovery or {},
            embedding=emb,
        )

    def search_playbooks(
        self, query: Optional[str] = None, domain: Optional[str] = None, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """Search procedural skill playbooks via semantic similarity or domain filtering."""
        emb = self.embedder.embed_query(query) if (query and self.embedder) else None
        return self.db.search_playbooks(query_embedding=emb, domain=domain, limit=limit)

    def get_working_memory(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve working memory scratchpad for an active session."""
        return self.db.get_working_memory(session_id)

    def update_working_memory(
        self,
        session_id: str,
        agent_role: Optional[str] = None,
        active_goal: Optional[str] = None,
        subtask_stack: Optional[List[Any]] = None,
        hypotheses: Optional[List[Any]] = None,
        attention_window: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """Update working memory scratchpad and goal state."""
        role = agent_role or self.agent_name
        return self.db.update_working_memory(
            session_id=session_id,
            agent_role=role,
            active_goal=active_goal,
            subtask_stack=subtask_stack,
            hypotheses=hypotheses,
            attention_window=attention_window,
        )

    def clear_working_memory(self, session_id: str) -> bool:
        """Clear working memory for an active session."""
        return self.db.clear_working_memory(session_id)

    def resolve_conflict(self, old_id: Any, new_id: Any, resolved_by: str = "user") -> bool:
        """Resolve an epistemic truth contradiction by marking old note as superseded."""
        return self.db.resolve_conflict_supersede(old_id=old_id, new_id=new_id, resolved_by=resolved_by)
