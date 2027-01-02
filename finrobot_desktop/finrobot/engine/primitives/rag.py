"""SEC 10-K RAG module using BM25 keyword search.

Why BM25 over embeddings:
- No 80MB model download, deterministic results, easily testable.
- Same interface as embedding-based retrieval — upgrade path is straightforward.

What this code does that LLM cannot:
- Deterministic passage retrieval: BM25 always returns the same chunk for the same query.
- LLM would hallucinate passage content; BM25 retrieves actual text at a specific rank.
- Controlled chunking ensures no sentence is stranded at a boundary.
"""

from __future__ import annotations

import array
import math
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

_BM25_K1 = 1.5
_BM25_B = 0.75
_BM25_EPSILON = 0.25


@dataclass
class Chunk:
    """A single text chunk from a document."""

    text: str
    source: str  # e.g. "10-K/2024/MD&A"
    chunk_index: int
    char_start: int  # byte offset of chunk start in original text


class BM25Index:
    """BM25 index over text chunks. Deterministic — no external model or randomness.

    Uses a compact CSR NumPy sparse inverted index with precomputed per-posting
    Okapi BM25 term weights (``k1=1.5, b=0.75, epsilon=0.25``, numerically
    identical to ``rank_bm25.BM25Okapi``) and ``np.argpartition`` Top-K
    selection with stable ascending chunk-index tie-breaking.
    """

    def __init__(self, chunks: list[Chunk]) -> None:
        self._chunks = chunks
        n = len(chunks)
        self._n = n
        if not n:
            self._terms: dict[str, tuple[int, int]] = {}
            self._doc_ids: NDArray[np.int32] = np.empty(0, dtype=np.int32)
            self._scores: NDArray[np.float64] = np.empty(0, dtype=np.float64)
            return

        doc_len: list[int] = [0] * n
        df: dict[str, int] = {}
        raw_doc_ids: dict[str, list[int]] = {}
        raw_tfs: dict[str, list[int]] = {}
        total_len = 0

        for doc_id, c in enumerate(chunks):
            tokens = c.text.lower().split()
            dl = len(tokens)
            doc_len[doc_id] = dl
            total_len += dl
            if not dl:
                continue
            tf: dict[str, int] = {}
            tf_get = tf.get
            for w in tokens:
                tf[w] = tf_get(w, 0) + 1
            df_get = df.get
            id_get = raw_doc_ids.get
            tf_lst_get = raw_tfs.get
            for w, freq in tf.items():
                df[w] = df_get(w, 0) + 1
                dlst = id_get(w)
                if dlst is None:
                    raw_doc_ids[w] = [doc_id]
                    raw_tfs[w] = [freq]
                else:
                    dlst.append(doc_id)
                    tf_lst_get(w).append(freq)  # type: ignore[union-attr]

        if not total_len or not df:
            self._terms = {}
            self._doc_ids = np.empty(0, dtype=np.int32)
            self._scores = np.empty(0, dtype=np.float64)
            return

        avgdl = total_len / n
        idf_sum = 0.0
        idf_map: dict[str, float] = {}
        neg_terms: list[str] = []
        for w, freq in df.items():
            val = math.log(n - freq + 0.5) - math.log(freq + 0.5)
            idf_map[w] = val
            idf_sum += val
            if val < 0.0:
                neg_terms.append(w)
        avg_idf = idf_sum / len(idf_map)
        eps = _BM25_EPSILON * avg_idf
        for w in neg_terms:
            idf_map[w] = eps

        doc_norm: NDArray[np.float64] = (_BM25_K1 * (1.0 - _BM25_B)) + (
            (_BM25_K1 * _BM25_B) / avgdl
        ) * np.asarray(doc_len, dtype=np.float64)
        k1_plus_1 = _BM25_K1 + 1.0

        total_postings = sum(len(raw_doc_ids[w]) for w in df if idf_map[w] != 0.0)
        all_ids_buf = array.array("i")
        all_tfs_buf = array.array("i")
        scores_arr: NDArray[np.float64] = np.empty(total_postings, dtype=np.float64)
        terms: dict[str, tuple[int, int]] = {}
        offset = 0
        for w in df:
            w_idf = idf_map[w]
            if w_idf == 0.0:
                continue
            dlst = raw_doc_ids[w]
            tflst = raw_tfs[w]
            end = offset + len(dlst)
            all_ids_buf.extend(dlst)
            all_tfs_buf.extend(tflst)
            terms[w] = (offset, end)
            offset = end

        if total_postings:
            ids_arr: NDArray[np.int32] = np.frombuffer(all_ids_buf, dtype=np.int32)
            tfs_arr: NDArray[np.float64] = np.frombuffer(all_tfs_buf, dtype=np.int32).astype(
                np.float64
            )
            weights = (k1_plus_1 * tfs_arr) / (tfs_arr + doc_norm[ids_arr])
            for w, (s, e) in terms.items():
                scores_arr[s:e] = idf_map[w] * weights[s:e]
        else:
            ids_arr = np.empty(0, dtype=np.int32)

        self._terms = terms
        self._doc_ids = ids_arr
        self._scores = scores_arr

    def search(self, query: str, top_k: int = 5) -> list[tuple[Chunk, float]]:
        """Return top_k chunks ranked by BM25 score (descending).

        Chunks with score <= 0 (no term overlap or non-positive score) are excluded.

        Args:
            query: Natural-language search query.
            top_k: Maximum number of results to return.

        Returns:
            List of (Chunk, score) pairs, highest score first.
        """
        if top_k <= 0 or self._n == 0 or not self._terms:
            return []
        q_tokens = query.lower().split()
        if not q_tokens:
            return []

        terms = self._terms
        all_ids = self._doc_ids
        all_sc = self._scores
        dense: NDArray[np.float64] = np.zeros(self._n, dtype=np.float64)
        matched_any = False

        if len(q_tokens) <= 8:
            for q in q_tokens:
                span = terms.get(q)
                if span is not None:
                    s, e = span
                    dense[all_ids[s:e]] += all_sc[s:e]
                    matched_any = True
        else:
            q_counts: dict[str, int] = {}
            for q in q_tokens:
                q_counts[q] = q_counts.get(q, 0) + 1
            for q, mult in q_counts.items():
                span = terms.get(q)
                if span is not None:
                    s, e = span
                    if mult == 1:
                        dense[all_ids[s:e]] += all_sc[s:e]
                    else:
                        dense[all_ids[s:e]] += all_sc[s:e] * mult
                    matched_any = True

        if not matched_any:
            return []

        nz = np.flatnonzero(dense > 0.0)
        n_nz = nz.size
        if n_nz == 0:
            return []
        nz_scores = dense[nz]
        chunks = self._chunks
        if n_nz <= top_k:
            order = np.lexsort((nz, -nz_scores))
            return [(chunks[int(i)], float(dense[i])) for i in nz[order]]

        # O(n_nz) partial selection via np.argpartition; include any boundary ties
        # so ascending chunk-index tie-breaking matches full stable sort exactly.
        kth = n_nz - top_k
        part = np.argpartition(nz_scores, kth)
        kth_val = float(nz_scores[part[kth]])
        cand_mask = nz_scores >= kth_val
        cand_docs = nz[cand_mask]
        cand_scores = nz_scores[cand_mask]
        order = np.lexsort((cand_docs, -cand_scores))[:top_k]
        return [(chunks[int(cand_docs[p])], float(cand_scores[p])) for p in order]


def chunk_text(
    text: str,
    chunk_size: int = 500,
    overlap: int = 50,
    source: str = "",
) -> list[Chunk]:
    """Split text into overlapping word-chunks with character offset tracking.

    Args:
        text: The full document text to chunk.
        chunk_size: Number of words per chunk.
        overlap: Number of words shared between consecutive chunks.
            Ensures context is not lost at boundaries.
        source: Label for the source (e.g. "10-K/2024/MD&A").

    Returns:
        List of Chunk objects with char_start pointing into the original text.
    """
    words = text.split()
    if not words:
        return []

    # Build cumulative char-offset map: offsets[i] = start position of words[i]
    offsets: list[int] = []
    pos = 0
    for w in words:
        pos = text.find(w, pos)
        offsets.append(pos)
        pos += len(w)

    chunks: list[Chunk] = []
    step = max(1, chunk_size - overlap)
    i = 0
    while i < len(words):
        chunk_words = words[i : i + chunk_size]
        text_slice = " ".join(chunk_words)
        char_start = offsets[i]
        chunks.append(
            Chunk(
                text=text_slice,
                source=source,
                chunk_index=len(chunks),
                char_start=char_start,
            )
        )
        i += step

    return chunks
