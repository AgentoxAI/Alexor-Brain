import os
import asyncio
import httpx
import fitz  # PyMuPDF
import io
import uuid
import cloudinary
import cloudinary.api
import cloudinary.uploader
from qdrant_client import QdrantClient, AsyncQdrantClient
from qdrant_client.http import models
from openai import AsyncOpenAI
from dotenv import load_dotenv

# Local imports
from database import get_db_session
from models import AgentDocument, Agent

# 1. SETUP & CONFIGURATION
# Ensuring we find the .env.local file correctly
base_dir = os.path.dirname(os.path.abspath(__file__))
load_dotenv(dotenv_path=os.path.join(base_dir, "../.env.local"))

# Cloudinary Config
cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True
)

# Qdrant Config
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION")
CLOUDINARY_FOLDER = os.getenv("CLOUDINARY_FOLDER")


# --- TASK 1: UPLOAD TO CLOUDINARY ---
async def upload_file(file_obj, filename):
    """
    Uploads a file-like object or path to Cloudinary.
    
    Args:
        file_obj (file-like or str): The file to upload.
        filename (str): The name of the file.
        
    Returns:
        tuple: (secure_url, public_id) or (None, None) on failure.
    """
    print(f"📤 Uploading {filename} to Cloudinary...")
    try:
        # Check if file_obj is a path (str) or a file-like object
        upload_target = file_obj
        
        # Note: cloudinary.uploader is synchronous usually, but we run it here.
        # If it blocks, it blocks the thread. Since we run this in a thread from app.py, it is fine.
        response = cloudinary.uploader.upload(
            upload_target,
            folder=CLOUDINARY_FOLDER,
            resource_type="raw", # Use raw for PDFs/docs to preserve original
            public_id=os.path.splitext(filename)[0], # Optional: use filename as public_id base
            use_filename=True,
            unique_filename=True
        )
        url = response.get("secure_url")
        public_id = response.get("public_id")
        print(f"✅ Uploaded! Direct URL: {url}")
        return url, public_id
    except Exception as e:
        print(f"❌ Upload failed: {e}")
        return None, None

async def delete_from_cloudinary(public_id):
    """Deletes a file from Cloudinary"""
    print(f"🗑️ Deleting from Cloudinary: {public_id}")
    try:
        cloudinary.uploader.destroy(public_id, resource_type="raw")
        return True
    except Exception as e:
        print(f"❌ Cloudinary delete failed: {e}")
        return False

# --- TASK 2: INGEST INTO QDRANT ---
async def ingest_to_qdrant(url, agent_id):
    """
    Downloads a PDF from a URL, extracts text, chunks it, embeds it, and upserts to Qdrant.
    
    Args:
        url (str): The URL of the PDF.
        agent_id (str): The Agent ID to associate the vectors with.
        
    Returns:
        bool: True if successful, False otherwise.
    """
    
    # Initialize clients LOCALLY to the async execution context (Event Loop)
    aclient = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    sync_q_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    async_q_client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    try:
        # 1. Ensure Collection Exists
        # FIX: Use sync_q_client instead of q_client
        if not sync_q_client.collection_exists(QDRANT_COLLECTION):
            print(f"🏗️ Creating collection: {QDRANT_COLLECTION}")
            sync_q_client.create_collection(
                collection_name=QDRANT_COLLECTION,
                vectors_config=models.VectorParams(size=1536, distance=models.Distance.COSINE)
            )

        print(f"📄 Processing PDF for Agent: {agent_id}...")
        
        # 2. Download File
        try:
            async with httpx.AsyncClient(timeout=60.0) as http:
                r = await http.get(url)
                r.raise_for_status()
                pdf_bytes = r.content
        except Exception as e:
            print(f"❌ Error downloading file from {url}: {e}")
            return False

        # 3. Extract Text
        text = ""
        try:
            with fitz.open(stream=io.BytesIO(pdf_bytes), filetype="pdf") as doc:
                for page in doc:
                    text += page.get_text()
                    
            if not text.strip():
                print("⚠️ Parsed text is empty. Skipping ingestion.")
                return False
                
        except Exception as e:
            print(f"❌ Error parsing PDF: {e}")
            return False

        # 4. Chunking
        chunks = [text[i:i+1000] for i in range(0, len(text), 800)]
        print(f"📦 Vectorizing {len(chunks)} chunks...")

        # 5. Embed & Upsert
        points = []
        
        # Optimization: Process in batches better
        for i, chunk in enumerate(chunks):
            try:
                res = await aclient.embeddings.create(input=[chunk], model="text-embedding-3-small")
                vector = res.data[0].embedding
                
                # Use UUID and add agent_id to payload for multi-user filtering
                points.append(models.PointStruct(
                    id=str(uuid.uuid4()), 
                    vector=vector, 
                    payload={
                        "text": chunk, 
                        "agent_id": agent_id,
                        "source_url": url
                    } 
                ))
                
                if len(points) >= 20:
                    await async_q_client.upsert(collection_name=QDRANT_COLLECTION, points=points)
                    # print(f"✅ Batch {i+1} uploaded...")
                    points = []
                    
            except Exception as e:
                print(f"⚠️ Error at chunk {i}: {e}")

        if points:
            await async_q_client.upsert(collection_name=QDRANT_COLLECTION, points=points)
            
        print(f"✨ RAG Pipeline Complete for Agent {agent_id}!")
        return True

    finally:
        # CLEANUP
        await async_q_client.close()
        # OpenAI client doesn't strictly need close for one-off but good practice if available
        # aclient.close() is async in some versions using httpx
        await aclient.close()


async def delete_agent_vectors(agent_id):
    """Deletes all vectors for a specific agent"""
    print(f"🗑️ Deleting vectors for Agent: {agent_id}")
    
    async_q_client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    try:
        await async_q_client.delete(
            collection_name=QDRANT_COLLECTION,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="agent_id",
                            match=models.MatchValue(value=agent_id),
                        )
                    ]
                )
            )
        )
        print("✅ Vectors deleted.")
        return True
    except Exception as e:
        print(f"❌ Vector delete failed: {e}")
        return False
    finally:
        await async_q_client.close()

async def delete_specific_file_vectors(agent_id, source_url):
    """Deletes vectors for a specific file (url) of an agent"""
    print(f"🗑️ Deleting vectors for Agent: {agent_id}, URL: {source_url}")
    
    async_q_client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    try:
        await async_q_client.delete(
            collection_name=QDRANT_COLLECTION,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="agent_id",
                            match=models.MatchValue(value=agent_id),
                        ),
                        models.FieldCondition(
                            key="source_url",
                            match=models.MatchValue(value=source_url),
                        )
                    ]
                )
            )
        )
        print(f"✅ Vectors deleted for {source_url}")
        return True
    except Exception as e:
        print(f"❌ Vector delete failed: {e}")
        return False
    finally:
        await async_q_client.close()


def background_ingest(file_path, original_filename, agent_id, document_id):
    """
    Background worker:
    1. Upload to Cloudinary
    2. Ingest to Qdrant
    3. Update AgentDocument with real Cloudinary URL
    4. Enable RAG tool on Agent
    """
    db = get_db_session()
    try:
        print(f"🔄 Starting background ingest for {original_filename} (Agent: {agent_id})")
        
        # 1. Upload to Cloudinary
        # upload_file is async, so we run it in event loop
        cloudinary_url, public_id = asyncio.run(upload_file(file_path, original_filename))
        
        if not cloudinary_url:
            print(f"❌ Cloudinary upload failed for {original_filename}")
            return

        # 2. Update Document Record (with cloudinary info)
        doc = db.query(AgentDocument).filter_by(id=document_id).first()
        if doc:
            doc.cloudinary_url = cloudinary_url
            doc.cloudinary_public_id = public_id
            db.commit()

        # 3. Ingest to Qdrant
        success = asyncio.run(ingest_to_qdrant(cloudinary_url, agent_id))
        
        if success:
            # 4. Enable RAG Tool on Agent
            agent = db.query(Agent).filter_by(id=agent_id).first()
            if agent and not agent.rag_tool:
                agent.rag_tool = True
                db.commit()
                print(f"✅ RAG tool enabled for Agent {agent_id}")
            
            print(f"✨ Background ingest complete for {original_filename}")
        else:
             print(f"❌ Qdrant ingest failed for {original_filename}")

    except Exception as e:
        print(f"❌ Background task error: {e}")
        db.rollback()
    finally:
        db.close()
        # Clean up local temp file
        if os.path.exists(file_path):
            os.remove(file_path)

# --- MAIN EXECUTION (FOR MANUAL TESTING) ---
async def main():
    # Define the agent_id for this specific ingestion
    current_agent_id = "agent_TEST_001" 
    pdf_path = "test_document.pdf" # Replace with real path if testing locally
    
    if os.path.exists(pdf_path):
        cloudinary_url, public_id = await upload_file(pdf_path, "test_document.pdf")
        if cloudinary_url:
            await ingest_to_qdrant(cloudinary_url, current_agent_id)
            # Cleanup demo
            # await delete_from_cloudinary(public_id)
            # await delete_agent_vectors(current_agent_id)
    else:
        print(f"ℹ️ Test file not found at {pdf_path}. Skipping manual test.")

if __name__ == "__main__":
    asyncio.run(main())