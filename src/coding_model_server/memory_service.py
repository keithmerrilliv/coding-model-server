import hashlib
import os
import logging
import time
from pathlib import Path
from typing import List, Dict, Any, Optional

# chromadb and sentence-transformers (which drags in torch + transformers,
# ~6-15s and hundreds of MB RSS) are imported lazily inside _init_db
# (DEV-139): importing them at module scope meant server.py's top-level
# import paid the full cost BEFORE uvicorn could bind /health, extending
# every redeploy outage window — though nothing on the chat path needs
# these libraries until memory is actually used.
try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    from coding_model_server.code_chunker import CodeChunker
    _chunker = CodeChunker()
except ImportError:
    _chunker = None

logger = logging.getLogger(__name__)

# Suppress noisy pypdf warnings about malformed PDF objects
logging.getLogger("pypdf").setLevel(logging.ERROR)

if _chunker is None:
    logger.warning("tree-sitter not available; language-aware chunking disabled")

# Max cosine DISTANCE for a hit to be returned (kept when distance <= this),
# so a HIGHER value is looser. The old 0.35 default was measured too strict to
# be useful: against the rebuilt Apple-docs collection a near-verbatim sentence
# scored 0.2757, but "MTLDevice" and "How do I create an MTLDevice and command
# queue?" both returned nothing, i.e. anything phrased as a question missed.
#
# 0.6 was then too loose (DEV-834). Replaying spec-title queries on 2026-09-27,
# every hit at 0.52 or above was off-topic ("cancelAction", a keyboard shortcut,
# for "cancel MLX generation" at 0.587; SwiftData's modelContainer for MLX's
# ModelContainer at 0.547), while the genuine matches (Metal renderer articles,
# presentationFrameIndex for a frame lifecycle) sat at 0.459-0.506. Below 0.52
# the bands still overlap; distance alone cannot split them.
MEMORY_RELEVANCE_THRESHOLD = float(os.getenv('MEMORY_RELEVANCE_THRESHOLD', '0.52'))
PDF_CHUNK_SIZE = int(os.getenv('PDF_CHUNK_SIZE', '1000'))
PDF_CHUNK_OVERLAP = int(os.getenv('PDF_CHUNK_OVERLAP', '200'))

# This file lives at src/coding_model_server/memory_service.py — two parents up reaches
# the repo root. Runtime state lives under var/ (see var/memory_db/). Resolve to
# an absolute path so the default works regardless of the caller's CWD.
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MEMORY_DB = os.getenv("CODING_MODEL_MEMORY_DB", str(_REPO_ROOT / "var" / "memory_db"))


def memory_title(document: str, limit: int = 80) -> str:
    """A short name for a retrieved chunk (DEV-834): its `# heading` when it has
    one (Apple-docs chunks start "# init(content:)"), else its first line."""
    for line in (document or "").splitlines():
        line = line.strip()
        if line:
            return line.lstrip("#").strip()[:limit]
    return ""


# DEV-924: a framework-scoped request may name symbols to look up by page
# title and carry more than one query. The chat route abandons retrieval after
# two seconds, so each of these bounds a cost, and none is an env knob: they
# are properties of the lookup, not of a deployment.
# One `get` carries every candidate title in a single `$in`.
EXACT_MAX_SYMBOLS = 60
# Each member is two substring probes over document text, not an equality.
EXACT_MAX_MEMBERS = 6
# With each page cut to a card (below), five fit the default 1,000-token
# budget with room left over.
EXACT_MAX_PAGES = 5
# A title match is injected as the head of its page: title, kind, abstract,
# declaration, availability and the opening of the discussion. A first chunk
# runs to 2,000 characters, so whole pages meant one or two filled the
# 4,000-character budget and nothing else was ever injected. At 500, five
# cards leave about 1,400 characters for an embedding hit.
EXACT_CARD_MAX_CHARS = 500
_CARD_CUT_MARK = " […]"
# Behind title cards, an embedding hit too long for the room left is cut to
# it rather than passed over, when the room is at least this much. A first
# chunk is up to 2,000 characters, so without this the hit rarely fitted;
# less than this is too little of an article to be worth its place.
TRIMMED_HIT_MIN_CHARS = 600
# A member is matched by a bare name, the least certain match of the three, so
# it never takes the room of the types named beside it.
EXACT_MAX_MEMBER_PAGES = 2
# The primary query plus three: each is an encode and an HNSW search.
MAX_EMBEDDING_QUERIES = 4
# Rows the member probe may return: eight a member at the cap. The probes
# share one read and Chroma returns rows in storage order, so a common name
# can use the rows a rare one needed. That mattered less while members came
# only from compiler errors; a spec's call spans bring names like `count` and
# `render` beside `endSubmission`, so the limit is double the first 24. A
# name with more pages than this is ambiguous anyway and is dropped.
_MEMBER_FETCH_LIMIT = 48


def _framework_where(frameworks: List[str]) -> Dict[str, Any]:
    """The metadata filter for one or several frameworks. One name is a plain
    equality, the same filter the delete endpoint documents; several need $in."""
    if len(frameworks) == 1:
        return {"framework": frameworks[0]}
    return {"framework": {"$in": list(frameworks)}}


def _distinct(values: Optional[List[str]], cap: int) -> List[str]:
    """Non-empty strings, stripped, first occurrence kept, at most *cap*."""
    out: List[str] = []
    for value in values or []:
        value = value.strip() if isinstance(value, str) else ""
        if value and value not in out:
            out.append(value)
            if len(out) == cap:
                break
    return out


def _row(doc_id: str, document: str, meta: Optional[Dict[str, Any]], *,
         match: str, distance: Optional[float]) -> Dict[str, Any]:
    """One retrieved chunk with what the callers need to rank and report it.

    ``page`` identifies the documentation page a chunk came from, so a later
    chunk of a page already included can be recognised. Only corpus documents
    have one: a chat memory's ``source`` is the literal "manual", which would
    make every such memory the same page.
    """
    meta = meta or {}
    source = meta.get("source") if meta.get("doc_title") else None
    return {
        "id": doc_id,
        "document": document,
        "distance": distance,
        "match": match,
        "title": meta.get("doc_title") or memory_title(document, limit=200),
        "framework": meta.get("framework"),
        "source": source,
        "page": source or doc_id,
    }


def _card(document: str, limit: int = EXACT_CARD_MAX_CHARS) -> str:
    """The head of a page, at most *limit* characters, marker included.

    A page that fits is returned as it is. A longer one is cut at the last
    line break or sentence end inside the limit, so the card ends on
    something whole, and is marked so the reader knows there was more. A cut
    with no such boundary in the last half of the room (one long unbroken
    line) falls back to the last space there, and failing that to the limit
    itself: a card cut back to its heading says nothing.

    A cut that lands inside a ``` fence closes it: the declaration is fenced,
    and an open fence would swallow every entry after this one.
    """
    if len(document) <= limit:
        return document
    room = limit - len(_CARD_CUT_MARK)
    head = document[:room]
    cut = max(head.rfind("\n"),
              max(head.rfind(end) for end in (". ", "! ", "? ")) + 1)
    if cut < room // 2:
        cut = head.rfind(" ")
    if cut >= room // 2:
        head = head[:cut]
    head = head.rstrip()
    if head.count("```") % 2:
        closing = "\n```"
        head = head[:room - len(closing)].rstrip() + closing
    return head + _CARD_CUT_MARK


def _owner_segment(source: Optional[str]) -> str:
    """The path segment above a member's page: `mtldevice` for
    `…/documentation/metal/mtldevice/makebuffer(length:options:)`."""
    parts = (source or "").rstrip("/").split("/")
    return parts[-2].lower() if len(parts) >= 2 else ""


EMBEDDING_MODEL = "all-MiniLM-L6-v2"


def _load_embedding_model(sentence_transformer_cls):
    """The embedding model, from the local HF cache when it is there.

    A plain load sends HEAD requests to huggingface.co even with the model
    cached, so a boot before DNS is up (or with HF unreachable) failed memory
    init for the whole process lifetime (DEV-918). Only a model that was never
    downloaded needs the network.
    """
    try:
        return sentence_transformer_cls(EMBEDDING_MODEL, device="cpu",
                                        local_files_only=True)
    except Exception as e:
        logger.info("Embedding model not loadable from the local cache (%s); "
                    "downloading", e)
        return sentence_transformer_cls(EMBEDDING_MODEL, device="cpu")


class MemoryService:
    def __init__(self, persist_directory: str = DEFAULT_MEMORY_DB):
        self.persist_directory = persist_directory
        self._collection = None
        self._embedding_model = None

        # Initialize automatically
        self._init_db()

    def _init_db(self, max_retries: int = 3):
        """Initialize ChromaDB and Embedding Model with retry for transient httpx errors."""
        # Deferred heavyweight imports — see the module docstring note
        # (DEV-139). First call pays the cost; the module import does not.
        import chromadb
        from sentence_transformers import SentenceTransformer

        for attempt in range(1, max_retries + 1):
            try:
                logger.info(f"Initializing Memory Service at {self.persist_directory}... (attempt {attempt}/{max_retries})")

                # Initialize Embedding Model (Force CPU to avoid RTX 5080 sm_120 compatibility issues)
                self._embedding_model = _load_embedding_model(SentenceTransformer)

                # Initialize ChromaDB Client
                self.client = chromadb.PersistentClient(path=self.persist_directory)

                # Get or Create Collection
                self._collection = self.client.get_or_create_collection(
                    name="qwen_agent_memory",
                    metadata={"hnsw:space": "cosine"} # Cosine similarity for semantic search
                )

                # An empty collection is not an error — a fresh install has one — but it
                # is indistinguishable from a working one at query time: every search
                # simply finds nothing above the relevance threshold and the completion
                # proceeds without context. No error, no log line. The July 2026 move of
                # the default path to var/ left the populated DB behind at the repo root
                # and RAG silently retrieved nothing until someone counted the rows by
                # hand. So say it once, loudly, at boot.
                try:
                    count = self._collection.count()
                except Exception as e:  # best-effort; never fail startup over a count
                    logger.info("Memory Service initialized successfully (count unavailable: %s).", e)
                    return

                if count == 0:
                    logger.warning(
                        "Memory collection is EMPTY at %s — RAG retrieval will return nothing "
                        "for every query, and will do so SILENTLY. If you expected memories "
                        "here, check CODING_MODEL_MEMORY_DB: a populated database left at "
                        "another path is the usual cause.",
                        self.persist_directory,
                    )
                else:
                    logger.info(
                        "Memory Service initialized successfully (%s documents at %s).",
                        f"{count:,}", self.persist_directory,
                    )
                return

            except Exception as e:
                logger.error(f"Failed to initialize Memory Service (attempt {attempt}/{max_retries}): {e}")
                if attempt < max_retries:
                    time.sleep(2)
                else:
                    raise

    def _get_embedding(self, text: str) -> List[float]:
        """Generate embedding for text using local model"""
        if not self._embedding_model:
            raise RuntimeError("Embedding model not initialized")
        return self._embedding_model.encode(text, show_progress_bar=False).tolist()

    def _add_batch(self, texts: List[str], metas: List[Dict[str, Any]]) -> int:
        """Embed, dedup, and insert many chunks with three calls, not 3×N.

        The per-chunk loop paid a separate CPU encode (per-call overhead
        dominates; batching is 10-30× faster), a separate ChromaDB dedup
        query, and a separate single-row add for every chunk — ~118
        sequential round-trips for a 200K-char ingest, all while the
        caller's request (and the agent turn behind it) waited (DEV-138).
        Returns the number of chunks actually inserted.
        """
        if not self._embedding_model:
            raise RuntimeError("Embedding model not initialized")

        hashes = [self._content_hash(t) for t in texts]
        try:
            existing = self._collection.get(
                where={"content_hash": {"$in": list(set(hashes))}})
            existing_hashes = {
                (m or {}).get("content_hash")
                for m in (existing.get("metadatas") or [])
            }
        except Exception as e:
            logger.warning("batch dedup lookup failed (%s) — inserting all", e)
            existing_hashes = set()

        timestamp = time.time()
        date_str = time.strftime("%Y-%m-%d %H:%M:%S")
        unique, seen = [], set()
        for text, meta, h in zip(texts, metas, hashes):
            if not text.strip() or h in existing_hashes or h in seen:
                continue
            seen.add(h)
            full_meta = {
                "timestamp": timestamp,
                "date": date_str,
                "source": "manual",
                "content_hash": h,
                **(meta or {}),
            }
            unique.append((text, full_meta))
        if not unique:
            return 0

        embeddings = self._embedding_model.encode(
            [t for t, _ in unique], show_progress_bar=False)
        # ID = content hash, so an upsert is the dedup (DEV-162): the
        # get-then-add pair let two concurrent identical inserts both pass
        # the check and both write. Same-content re-ingest now overwrites
        # its own row instead of adding a duplicate.
        ids = [m["content_hash"] for _, m in unique]
        self._collection.upsert(
            documents=[t for t, _ in unique],
            embeddings=[e.tolist() for e in embeddings],
            metadatas=[m for _, m in unique],
            ids=ids,
        )
        self._warn_if_collection_large()
        logger.info("Batch memory insert: %d chunks (%d duplicates skipped)",
                    len(unique), len(texts) - len(unique))
        return len(unique)

    def _content_hash(self, text: str) -> str:
        """SHA-256 hex digest of text, used for deduplication.

        SHA-256 (not MD5): not security-critical here, but using a
        cryptographic-looking hash invites future misuse and MD5 is
        widely flagged by static analyzers. Truncate to 32 hex chars
        (128 bits) to match the previous storage size for any existing
        ChromaDB rows that already carry a content_hash field.
        """
        return hashlib.sha256(text.encode()).hexdigest()[:32]

    def add_memory(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Add a new memory string to the database. Returns dict with status on success, error on failure."""
        if not text or not text.strip():
            return {"error": "Text cannot be empty"}

        try:
            # The content hash IS the document id, so dedup is atomic at the
            # storage layer (DEV-162). The old get-then-add pair let two
            # concurrent identical POSTs both pass the check and both insert.
            content_hash = self._content_hash(text)
            existing = self._collection.get(ids=[content_hash], limit=1)
            if existing and existing["ids"]:
                logger.info("Duplicate memory skipped (hash %s)", content_hash[:8])
                return {"status": "duplicate", "id": existing["ids"][0]}

            timestamp = time.time()
            embedding = self._get_embedding(text)

            # Default metadata
            meta = {
                "timestamp": timestamp,
                "date": time.strftime("%Y-%m-%d %H:%M:%S"),
                "source": "manual",
                "content_hash": content_hash,
            }
            if metadata:
                meta.update(metadata)

            # upsert, not add: a racing writer that inserted the same hash
            # between the check above and here overwrites with identical
            # content instead of creating a second row.
            self._collection.upsert(
                documents=[text],
                embeddings=[embedding],
                metadatas=[meta],
                ids=[content_hash],
            )

            logger.info("Memory saved: %s", content_hash[:8])
            self._warn_if_collection_large()
            return {"status": "success", "id": content_hash}

        except Exception as e:
            logger.error(f"Error adding memory: {e}")
            return {"error": str(e)}

    # Collections grow without bound (every SAVE_MEMORY, PDF, and codebase
    # ingest accumulates). No automatic eviction — deleting memories is a
    # judgment call — but the operator gets a warning as retrieval quality
    # and per-query scan cost start to degrade (DEV-162).
    MEMORY_COUNT_WARN_THRESHOLD = int(
        os.getenv("CODING_MODEL_MEMORY_COUNT_WARN", "100000"))

    def _warn_if_collection_large(self) -> None:
        try:
            count = self._collection.count()
        except Exception:
            return
        if count >= self.MEMORY_COUNT_WARN_THRESHOLD:
            logger.warning(
                "memory collection holds %d documents (>= warn threshold %d) — "
                "retrieval quality and query cost degrade as it grows; consider "
                "pruning old sources or raising CODING_MODEL_MEMORY_COUNT_WARN",
                count, self.MEMORY_COUNT_WARN_THRESHOLD,
            )

    def delete_memories(self, ids: Optional[List[str]] = None,
                        where: Optional[Dict[str, Any]] = None,
                        allow_delete_all: bool = False) -> Dict[str, Any]:
        """Delete documents by id and/or metadata filter. Returns the count.

        The collection was append-only until now, which meant a bad ingest could
        only be undone by archiving the whole store and rebuilding — that is
        exactly what removing one test row cost on 2026-08-03. It also made the
        provenance work only half useful: chunks record their framework and
        source URL, but there was no way to act on that and refresh one
        framework at a time.

        Deleting EVERYTHING requires allow_delete_all, because chromadb treats
        an empty filter as "match all". Without that guard a caller that meant
        to pass a filter, and passed an empty dict by mistake, silently wipes
        the collection — the failure mode this method exists to make
        recoverable, so it must not be the easy one to hit.
        """
        if not ids and not where and not allow_delete_all:
            return {"error": "refusing to delete with no ids and no filter; "
                             "pass allow_delete_all to wipe the collection"}
        try:
            before = self._collection.count()
            # chromadb rejects an empty `where` dict, so only pass real filters.
            kwargs: Dict[str, Any] = {}
            if ids:
                kwargs["ids"] = ids
            if where:
                kwargs["where"] = where
            self._collection.delete(**kwargs)
            after = self._collection.count()
            deleted = before - after
            logger.info("Deleted %d memories (ids=%s where=%s) — %d remain",
                        deleted, len(ids) if ids else 0, where, after)
            return {"status": "success", "deleted": deleted, "remaining": after}
        except Exception as e:
            logger.error("Error deleting memories: %s", e)
            return {"error": str(e)}

    def add_memory_chunked(self, text: str, source: str, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Add text to the database using language-aware chunking when possible.

        If *source* has a recognized code extension and tree-sitter is available,
        the text is parsed into AST-aware chunks. Otherwise a simple sliding-window
        chunker is used (2000 chars, 300 overlap).

        Returns dict with status and chunks_added count.
        """
        if not text or not text.strip():
            return {"error": "Text cannot be empty"}

        ext = os.path.splitext(source)[1].lower() if source else ""
        # Fall back to bare filename for Makefile, Dockerfile, etc.
        if not ext and source:
            ext = os.path.basename(source)

        # Try tree-sitter chunking
        if _chunker and ext and _chunker.get_lang_name(ext):
            chunks = _chunker.chunk_text(text, ext)
        elif _chunker:
            chunks = _chunker.simple_chunk(text, source or "<unknown>", 2000)
        else:
            # Fallback: simple sliding-window (no tree-sitter available)
            chunks = self._simple_chunk(text, source or "<unknown>", 2000, 300)

        if not chunks:
            # Single chunk fallback
            return self.add_memory(text, metadata={"source": source or "manual", **(metadata or {})})

        texts, metas = [], []
        for i, chunk in enumerate(chunks):
            chunk_meta = {
                "source": chunk.get("metadata", {}).get("source", source or "manual"),
                "node_type": chunk.get("metadata", {}).get("type", "plain_text"),
                "context": chunk.get("metadata", {}).get("context", ""),
                "chunk_index": i,
            }
            if metadata:
                chunk_meta.update(metadata)
            texts.append(chunk["text"])
            metas.append(chunk_meta)

        try:
            added = self._add_batch(texts, metas)
        except Exception as e:
            logger.error("Batched ingest failed: %s", e)
            return {"error": str(e)}
        return {"status": "success", "chunks_added": added}

    @staticmethod
    def _simple_chunk(text: str, source: str, max_chars: int = 2000, overlap: int = 300) -> List[Dict]:
        """Fallback sliding-window chunker for when tree-sitter is unavailable.

        Mirrors CodeChunker.simple_chunk() from code_chunker.py so that chunk
        boundaries stay consistent regardless of which path is taken.
        """
        chunks = []
        start = 0
        while start < len(text):
            end = start + max_chars
            chunks.append({
                "text": text[start:end],
                "metadata": {"source": source, "type": "plain_text"}
            })
            if end >= len(text):
                break
            start += (max_chars - overlap)
        return chunks

    def ingest_pdf(self, file_path: str) -> Dict[str, Any]:
        """Read a PDF, chunk it, and add to vector store"""
        if not PdfReader:
            return {"error": "pypdf library not installed"}

        if not os.path.exists(file_path):
            return {"error": f"File not found: {file_path}"}

        try:
            reader = PdfReader(file_path)
            filename = os.path.basename(file_path)
            total_pages = len(reader.pages)

            logger.info(f"Ingesting PDF: {filename} ({total_pages} pages)")

            full_text = ""
            for i, page in enumerate(reader.pages):
                page_text = page.extract_text()
                if page_text:
                    full_text += f"\n--- Page {i+1} ---\n{page_text}"

            if not full_text.strip():
                return {"error": "No extractable text found in PDF"}

            chunks = self._simple_chunk(full_text, filename, PDF_CHUNK_SIZE, PDF_CHUNK_OVERLAP)
            chunks_added = self._add_batch(
                [c["text"] for c in chunks],
                [{"source": filename, "type": "pdf", "chunk_index": i}
                 for i in range(len(chunks))],
            )

            return {
                "status": "success",
                "filename": filename,
                "pages": total_pages,
                "chunks": chunks_added
            }

        except Exception as e:
            logger.error(f"Failed to ingest PDF {file_path}: {e}")
            return {"error": str(e)}

    def search_memory(self, query: str, n_results: int = 3,
                      frameworks: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Search for relevant memories, filtered by cosine distance threshold.

        *frameworks* restricts the search to documents whose ``framework``
        metadata is one of the names given (DEV-924). The filter is applied by
        Chroma before ranking, so the n_results are the nearest pages OF those
        frameworks; filtering afterwards would return whatever was left of an
        unrestricted top n, often nothing.

        Returns a list of dicts with 'document' and 'distance' keys.
        """
        if not query or not query.strip():
            return []

        try:
            query_embedding = self._get_embedding(query)

            query_kwargs: Dict[str, Any] = {}
            if frameworks:
                query_kwargs["where"] = _framework_where(frameworks)
            results = self._collection.query(
                query_embeddings=[query_embedding],
                n_results=n_results,
                include=["documents", "distances"],
                **query_kwargs
            )

            documents = results['documents'][0] if results['documents'] else []
            distances = results['distances'][0] if results.get('distances') else []

            filtered = []
            for doc, dist in zip(documents, distances):
                if dist <= MEMORY_RELEVANCE_THRESHOLD:
                    filtered.append({"document": doc, "distance": dist})

            return filtered

        except Exception as e:
            logger.error(f"Error searching memory: {e}")
            return []

    def lookup_titles(self, symbols: Optional[List[str]],
                      members: Optional[List[str]],
                      frameworks: Optional[List[str]]) -> List[Dict[str, Any]]:
        """Pages whose title IS one of the names given, inside *frameworks*.

        An embedding ranks a near-verbatim symbol name at about 0.28 and prose
        about it at 0.41 to 0.48, and cannot tell signal from noise between
        0.46 and 0.51. A title match has no such band: the page titled
        `MTLCommandBuffer` is the page about MTLCommandBuffer (DEV-924).

        *symbols* are type names in the caller's priority order; *members* are
        member names from compiler errors. Two reads, whatever the counts:

        * one ``get`` for every symbol as an exact ``doc_title``;
        * one ``get`` probing document text for each member, because a
          method's title is its signature (`makeBuffer(length:options:)`) and
          no equality matches that. Every page's first chunk opens with
          ``# <title>``, so ``# name(`` finds the method and ``# name`` at the
          end of its line finds the property.

        Both are limited to first chunks, so a page is returned once.

        A member page is kept only when it is unambiguous: its owner (the path
        segment above it) is one of *symbols*, or it is the only page of that
        name in the frameworks. `count` alone names a dozen pages, and the
        wrong one at the head of the context is worse than none.

        Returns at most EXACT_MAX_PAGES rows, member pages first (a member
        is the most specific thing the caller named), then symbols in the
        order given.

        Without *frameworks* nothing is looked up: an unscoped title match is
        how a page from the wrong framework gets in.
        """
        symbols = _distinct(symbols, EXACT_MAX_SYMBOLS)
        members = _distinct(members, EXACT_MAX_MEMBERS)
        if not symbols and not members:
            return []
        if not frameworks:
            logger.debug("exact title lookup skipped: %d symbol(s) and %d "
                         "member(s) came with no framework filter",
                         len(symbols), len(members))
            return []

        scope = _framework_where(frameworks)
        rows: List[Dict[str, Any]] = []
        try:
            if symbols:
                rows += self._exact_rows(self._collection.get(
                    where={"$and": [scope, {"doc_title": {"$in": symbols}},
                                    {"chunk_index": 0}]},
                    include=["documents", "metadatas"],
                    # Two pages a title: the same name in two frameworks.
                    limit=2 * len(symbols),
                ))
            if members:
                probes: List[Dict[str, Any]] = [
                    {"$contains": f"# {m}{end}"}
                    for m in members for end in ("(", "\n")]
                known = {r["id"] for r in rows}
                rows += [r for r in self._exact_rows(self._collection.get(
                    where={"$and": [scope, {"chunk_index": 0}]},
                    where_document={"$or": probes},
                    include=["documents", "metadatas"],
                    limit=_MEMBER_FETCH_LIMIT,
                )) if r["id"] not in known]
        except Exception as e:
            logger.error("Error in exact title lookup: %s", e)
            return []

        # Chroma returns rows in storage order; make the choice among equal
        # titles a stated one.
        order = {name: i for i, name in enumerate(frameworks)}
        rows.sort(key=lambda r: (order.get(r["framework"], len(order)),
                                 r["source"] or ""))

        owners: Dict[str, int] = {}
        for i, symbol in enumerate(symbols):
            owners.setdefault(symbol.split(".")[-1].lower(), i)

        pages: List[Dict[str, Any]] = []
        for member in members:
            named = [r for r in rows
                     if r["title"] == member or r["title"].startswith(member + "(")]
            owned = sorted((r for r in named
                            if _owner_segment(r["source"]) in owners),
                           key=lambda r: owners[_owner_segment(r["source"])])
            if owned:
                pages.append(owned[0])
            elif len(named) == 1:
                pages.append(named[0])
            if len(pages) == EXACT_MAX_MEMBER_PAGES:
                break
        for symbol in symbols:
            page = next((r for r in rows if r["title"] == symbol), None)
            if page is not None and page not in pages:
                pages.append(page)
        return pages[:EXACT_MAX_PAGES]

    @staticmethod
    def _exact_rows(found: Dict[str, Any]) -> List[Dict[str, Any]]:
        ids = found.get("ids") or []
        documents = found.get("documents") or []
        metadatas = found.get("metadatas") or [None] * len(ids)
        return [_row(doc_id, document, meta, match="title", distance=None)
                for doc_id, document, meta in zip(ids, documents, metadatas)
                if document]

    def search_queries(self, queries: List[str], n_results: int = 5,
                       frameworks: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Several embedding searches merged into one ranking (DEV-924).

        Each query is its own search under the same framework filter and the
        same relevance ceiling as ``search_memory``. A document that more than
        one query finds is kept once, at its best distance. Returns rows
        nearest first; the caller decides how many to keep.
        """
        queries = _distinct(queries, MAX_EMBEDDING_QUERIES)
        if not queries:
            return []
        try:
            query_kwargs: Dict[str, Any] = {}
            if frameworks:
                query_kwargs["where"] = _framework_where(frameworks)
            results = self._collection.query(
                query_embeddings=[self._get_embedding(q) for q in queries],
                n_results=n_results,
                include=["documents", "distances", "metadatas"],
                **query_kwargs
            )
            best: Dict[str, Dict[str, Any]] = {}
            # One list of results per query, in the order the queries went in.
            for ids, documents, distances, metadatas in zip(
                    results["ids"], results["documents"], results["distances"],
                    results.get("metadatas") or [[]] * len(queries)):
                metadatas = metadatas or [None] * len(ids)
                for doc_id, document, distance, meta in zip(
                        ids, documents, distances, metadatas):
                    if distance > MEMORY_RELEVANCE_THRESHOLD:
                        continue
                    if doc_id not in best or distance < best[doc_id]["distance"]:
                        best[doc_id] = _row(doc_id, document, meta,
                                            match="embedding", distance=distance)
            return sorted(best.values(), key=lambda r: r["distance"])
        except Exception as e:
            logger.error(f"Error searching memory: {e}")
            return []

    def retrieve(self, query: str, *,
                 frameworks: Optional[List[str]] = None,
                 symbols: Optional[List[str]] = None,
                 members: Optional[List[str]] = None,
                 queries: Optional[List[str]] = None,
                 n_results: int = 5) -> Dict[str, Any]:
        """Exact title matches, then embedding hits that are not those pages.

        Returns ``{"exact": rows, "hits": rows, "queries": n}``: the title
        matches in priority order, at most *n_results* embedding hits nearest
        first, and how many embedding queries ran (*query* first, then
        *queries*, capped at MAX_EMBEDDING_QUERIES).
        """
        exact = self.lookup_titles(symbols, members, frameworks)
        asked = _distinct([query, *(queries or [])], MAX_EMBEDDING_QUERIES)
        included = {r["page"] for r in exact}
        hits = [h for h in self.search_queries(asked, n_results=n_results,
                                               frameworks=frameworks)
                if h["page"] not in included]
        return {"exact": exact, "hits": hits[:n_results], "queries": len(asked)}

    def get_context_string(self, query: str, max_tokens: int = 1000,
                           stats: Optional[Dict[str, Any]] = None,
                           frameworks: Optional[List[str]] = None,
                           symbols: Optional[List[str]] = None,
                           members: Optional[List[str]] = None,
                           queries: Optional[List[str]] = None) -> str:
        """Get a formatted string of relevant memories for prompt injection.

        Truncates output to approximately max_tokens (estimated at 4 chars/token).

        If *stats* is provided it is populated with what retrieval actually
        found — ``hits`` and ``best_distance`` — for the dashboard's RAG panel
        (DEV-501). An out-parameter rather than a changed return type, matching
        ``call_agent(..., meta=meta)`` elsewhere, so the many callers and mocks
        that just want the string are unaffected.

        best_distance is the diagnostic that matters: DEV-494 shipped confident
        nonsense at 0.508 while genuine matches score 0.28-0.45, and a bare
        count could not tell those apart.

        *frameworks* is handed to ``search_memory`` as its filter (DEV-924).

        *symbols*, *members* and *queries* switch to ``retrieve``: pages whose
        title is one of the names come first, then the embedding hits of
        *query* and *queries* together. All of it shares *max_tokens*; an
        entry that does not fit is passed over so a shorter one behind it can
        still use the room. A title match is injected as a card, the head of
        its page (``_card``). An embedding hit is injected whole when it
        fits; behind title cards, one that does not fit is cut to the room
        left if that is at least TRIMMED_HIT_MIN_CHARS, and its source says
        ``trimmed``. With no card injected an embedding hit is whole or
        absent, as before. *stats* then also carries ``exact_hits`` and
        ``queries``, ``hits`` counts both kinds, each source says how it
        matched, and ``best_distance`` stays the best EMBEDDING distance: a
        title match has no distance and none is invented for it.
        """
        detailed = bool(symbols or members or queries)
        if detailed:
            found = self.retrieve(query, frameworks=frameworks, symbols=symbols,
                                  members=members, queries=queries, n_results=5)
            memories = found["exact"] + found["hits"]
        else:
            # Passed only when set, so an unfiltered call is the same call it
            # has always been.
            search_kwargs = {"frameworks": frameworks} if frameworks else {}
            memories = self.search_memory(query, n_results=5, **search_kwargs)
        if stats is not None:
            stats["hits"] = len(memories)
            stats["best_distance"] = (
                min((m["distance"] for m in memories if m.get("distance") is not None),
                    default=None)
            )
            if detailed:
                stats["exact_hits"] = len(found["exact"])
                stats["queries"] = found["queries"]

        if not memories:
            return ""

        char_budget = max_tokens * 4
        header = "## RELEVANT MEMORIES (FACTS & DECISIONS):\n"
        context_str = header
        injected = []
        trimmed: List[Dict[str, Any]] = []
        cards = 0
        for mem in memories:
            is_card = mem.get("match") == "title"
            body = _card(mem["document"]) if is_card else mem["document"]
            entry = f"{len(injected) + 1}. {body}\n"
            if len(context_str) + len(entry) > char_budget:
                if not detailed:
                    break
                # What is left for this entry's text, its number and newline
                # taken off.
                room = char_budget - len(context_str) - (len(entry) - len(body))
                if is_card or not cards or room < TRIMMED_HIT_MIN_CHARS:
                    continue
                entry = f"{len(injected) + 1}. {_card(body, limit=room)}\n"
                trimmed.append(mem)
            context_str += entry
            injected.append(mem)
            cards += is_card
        if stats is not None:
            # DEV-834: WHICH documents went into the prompt, not only how many.
            # Without this every relevance question needed a replay of the query.
            stats["sources"] = [
                {"title": memory_title(m["document"]),
                 "distance": (round(m["distance"], 3)
                              if m.get("distance") is not None else None),
                 **({"match": m["match"]} if detailed else {}),
                 # Truthful about a hit that went in cut short.
                 **({"trimmed": True} if any(m is t for t in trimmed) else {})}
                for m in injected]

        if context_str == header:
            return ""

        return context_str + "\n"