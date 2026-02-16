import os
import cloudinary
import cloudinary.api
import base64
from qdrant_client import QdrantClient
from qdrant_client.http import models
from dotenv import load_dotenv

# Load environment variables
load_dotenv(dotenv_path="../.env.local")

# --- 1. Cloudinary Setup & Reset ---
CLOUDINARY_FOLDER = os.getenv("CLOUDINARY_FOLDER")

# Configure Cloudinary
cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True
)

def reset_cloudinary():
    """
    Cleans up the Cloudinary folder by deleting all assets and recreating the folder.
    Use with caution!
    """
    print(f"--- Resetting Cloudinary Folder: {CLOUDINARY_FOLDER} ---")
    try:
        # Delete all assets with the folder prefix
        # resource_type can be "image", "video", or "raw"
        for r_type in ["image", "video", "raw"]:
            print(f"Deleting {r_type} assets...")
            cloudinary.api.delete_resources_by_prefix(f"{CLOUDINARY_FOLDER}/", resource_type=r_type)
        
        # Delete the empty folder itself to 'reset' it
        try:
            cloudinary.api.delete_folder(CLOUDINARY_FOLDER)
            print(f"Folder '{CLOUDINARY_FOLDER}' deleted.")
        except Exception:
            print(f"Folder '{CLOUDINARY_FOLDER}' was already empty or didn't exist.")

        # Re-create folder (implicitly created on first upload, 
        # but we can call create_folder to be explicit)
        cloudinary.api.create_folder(CLOUDINARY_FOLDER)
        print(f"✅ Cloudinary folder '{CLOUDINARY_FOLDER}' is now clean.")
    except Exception as e:
        print(f"❌ Cloudinary Error: {e}")

# --- 2. Qdrant Setup & Reset ---
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION")

# Initialize Client
q_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def reset_qdrant():
    """
    Cleans up the Qdrant Collection by recreating it.
    This effectively deletes all vectors.
    """
    print(f"--- Resetting Qdrant Collection: {QDRANT_COLLECTION} ---")
    try:
        # recreate_collection is the 'clean' way to drop and start new
        # Note: adjust size (1536 for OpenAI) and distance as needed
        q_client.recreate_collection(
            collection_name=QDRANT_COLLECTION,
            vectors_config=models.VectorParams(
                size=1536, 
                distance=models.Distance.COSINE
            )
        )
        print(f"✅ Qdrant collection '{QDRANT_COLLECTION}' is now clean.")
    except Exception as e:
        print(f"❌ Qdrant Error: {e}")

if __name__ == "__main__":
    reset_cloudinary()
    print("-" * 30)
    reset_qdrant()