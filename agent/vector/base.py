"""
Base Vector Store Interface
Defines the contract for all vector store implementations
"""
from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional


class BaseVectorStore(ABC):
    """Abstract base class for vector store implementations"""
    
    @abstractmethod
    async def upsert(
        self,
        vector_id: Optional[str],
        embedding: List[float],
        metadata: Dict[str, Any],
        namespace: str
    ) -> str:
        """Insert or update a single vector"""
        pass
    
    @abstractmethod
    async def upsert_batch(
        self,
        vector_ids: Optional[List[str]],
        embeddings: List[List[float]],
        metadatas: List[Dict[str, Any]],
        namespace: str
    ) -> List[str]:
        """Insert or update multiple vectors"""
        pass
    
    @abstractmethod
    async def query(
        self,
        embedding: List[float],
        namespace: str,
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Query similar vectors"""
        pass
    
    @abstractmethod
    async def delete(
        self,
        vector_id: str,
        namespace: str
    ) -> bool:
        """Delete a vector"""
        pass
    
    @abstractmethod
    async def get_by_id(
        self,
        vector_id: str,
        namespace: str
    ) -> Optional[Dict[str, Any]]:
        """Get a vector by ID"""
        pass

    async def delete_where(
        self,
        namespace: str,
        where: Dict[str, Any],
        id_prefix: Optional[str] = None,
    ) -> int:
        """Delete every vector in ``namespace`` whose metadata matches ``where``.

        ``where`` uses the Chroma/Pinecone filter syntax the pipelines already
        query with: plain ``{"field": value}`` equality, ``{"field": {"$eq": v}}``,
        ``{"field": {"$in": [...]}}`` and ``{"$and": [...]}`` / ``{"$or": [...]}``.
        ``id_prefix`` is an optional hint for stores that can only enumerate ids
        by prefix (Pinecone serverless); every vector the pipelines write has an
        id starting with ``{user_id}_{thread_id}_``. Matching is always decided on
        the metadata, never on the prefix alone.

        Returns the number of vectors deleted. Deleting what is not there
        returns 0. Raises when the store cannot be reached or refuses the delete,
        so the caller can report "retry later".
        """
        raise NotImplementedError(f"{type(self).__name__} does not support delete_where")


def match_where(metadata: Optional[Dict[str, Any]], where: Dict[str, Any]) -> bool:
    """Evaluate a ``delete_where`` filter against one vector's metadata, for
    stores that have to filter client-side. Unknown operators never match, so
    an unsupported filter deletes nothing rather than too much."""
    metadata = metadata or {}
    if not isinstance(where, dict) or not where:
        return False
    for key, cond in where.items():
        if key == "$and":
            if not isinstance(cond, list) or not all(match_where(metadata, c) for c in cond):
                return False
        elif key == "$or":
            if not isinstance(cond, list) or not any(match_where(metadata, c) for c in cond):
                return False
        elif key.startswith("$"):
            return False
        elif isinstance(cond, dict):
            if key not in metadata:
                return False
            value = metadata[key]
            for op, operand in cond.items():
                if op == "$eq":
                    if value != operand:
                        return False
                elif op == "$in":
                    if not isinstance(operand, (list, tuple, set)) or value not in operand:
                        return False
                else:
                    return False
        else:
            if key not in metadata or metadata[key] != cond:
                return False
    return True
