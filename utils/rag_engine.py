import os
from dotenv import load_dotenv
from openai import AsyncOpenAI
from qdrant_client import QdrantClient, AsyncQdrantClient
from qdrant_client.http import models

# Load environment variables
load_dotenv(dotenv_path="../.env.local")

# Configuration (from .env.local)
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "alexor_db_dev")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

async def query_local_rag(query_text: str, agent_id: str):
    """
    Retrieve relevant chunks for a specific agent using metadata filtering.
    
    Args:
        query_text (str): The search query.
        agent_id (str): The ID of the agent to filter results by.
        
    Returns:
        str: A concatenated string of relevant text chunks, or empty string if no match.
    """
    
    # Initialize clients LOCALLY to ensure fresh connection/event loop
    aclient = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    async_q_client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    try:
        # 1. Generate Query Vector
        emb_res = await aclient.embeddings.create(
            input=[query_text],
            model="text-embedding-3-small"
        )
        query_vector = emb_res.data[0].embedding

        # 2. Filtered Semantic Search
        search_result = await async_q_client.query_points(
            collection_name=COLLECTION_NAME,
            query=query_vector,
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="agent_id", 
                        match=models.MatchValue(value=agent_id), 
                    )
                ]
            ),
            limit=3,
            with_payload=True
        )
        
        if not search_result.points:
            return ""
        
        context_parts = [hit.payload.get("text", "") for hit in search_result.points]
        return "\n---\n".join(context_parts)

    except Exception as e:
        print(f"❌ RAG Engine Error: {type(e).__name__} - {e}")
        return ""
    finally:
        await async_q_client.close()
        await aclient.close()

# Sync client for compatibility with older scripts or initializers
def get_sync_qdrant_client():
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

# Global sync client instance
q_client = get_sync_qdrant_client()