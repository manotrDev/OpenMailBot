"""
IMAP Database Cleanup Utility

Standalone script to remove existing entries from IMAP SQL database.
Can be used as a utility function or run directly from terminal.

Usage:
    python imap_cleanup.py --user user@example.com  # Clear specific user
    python imap_cleanup.py --all                      # Clear all entries
"""

import sys
import os
import logging
from typing import Optional, Dict, Any
from datetime import datetime

# Setup path to import from backend and parent directories
script_dir = os.path.abspath(os.path.dirname(__file__))  # backend/services/
backend_dir = os.path.abspath(os.path.join(script_dir, '..'))  # backend/
project_root = os.path.abspath(os.path.join(backend_dir, '..'))  # project root

sys.path.insert(0, script_dir)
sys.path.insert(0, backend_dir)
sys.path.insert(0, project_root)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("imap_cleanup")


def clear_imap_database_entries(user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Remove existing entries from IMAP SQL database.
    
    Args:
        user_id: If provided, clear only entries for this user.
                If None, clear all entries (be careful!).
    
    Returns:
        Dict with operation results: {
            "success": bool,
            "deleted": int,
            "message": str,
            "timestamp": str
        }
    """
    try:
        # Ensure environment variables are set before importing
        if not os.getenv("IMAP_ENCRYPTION_SALT"):
            logger.warning("⚠️  IMAP_ENCRYPTION_SALT not set, setting to default for cleanup")
            os.environ["IMAP_ENCRYPTION_SALT"] = "cleanup-default-salt"
        
        # Try relative import first (when running from backend/services/)
        try:
            from imap_database import IMAPDatabaseManager
        except ImportError:
            # Fallback to absolute import
            from backend.services.imap_database import IMAPDatabaseManager
        
        _imap_available = True
    except (ImportError, OSError) as e:
        logger.error(f"❌ Failed to import IMAP services: {e}")
        logger.error(f"   Tried to import from: {script_dir}")
        logger.error(f"   Tried to import from: {backend_dir}")
        if "IMAP_ENCRYPTION_SALT" in str(e):
            logger.error(f"   Required: Set IMAP_ENCRYPTION_SALT environment variable")
        return {
            "success": False,
            "deleted": 0,
            "message": f"IMAP services not available: {e}",
            "timestamp": datetime.utcnow().isoformat()
        }
    
    if not _imap_available or IMAPDatabaseManager is None:
        logger.error("❌ IMAP services not available")
        return {
            "success": False,
            "deleted": 0,
            "message": "IMAP services not available",
            "timestamp": datetime.utcnow().isoformat()
        }
    
    try:
        db_manager = IMAPDatabaseManager()
        deleted_count = 0
        
        if user_id:
            logger.info(f"🗑️  Clearing IMAP entries for user: {user_id}")
            # Delete entries for specific user
            deleted_count = db_manager.delete_user_entries(user_id)
            message = f"Deleted {deleted_count} IMAP entries for user {user_id}"
        else:
            logger.warning("⚠️  Clearing ALL IMAP entries from database (this is permanent!)")
            # Delete all entries
            deleted_count = db_manager.delete_all_entries()
            message = f"Deleted {deleted_count} IMAP entries (all users)"
        
        logger.info(f"✅ {message}")
        return {
            "success": True,
            "deleted": deleted_count,
            "message": message,
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        logger.error(f"❌ Error clearing IMAP database: {str(e)}", exc_info=True)
        return {
            "success": False,
            "deleted": 0,
            "message": f"Error: {str(e)}",
            "timestamp": datetime.utcnow().isoformat()
        }


if __name__ == "__main__":
    """
    Standalone CLI usage:
        python imap_cleanup.py --user user@example.com    # Clear specific user
        python imap_cleanup.py --all                        # Clear all entries
    """
    import argparse
    
    parser = argparse.ArgumentParser(description="Clear IMAP database entries")
    parser.add_argument("--user", type=str, help="Clear entries for specific user email")
    parser.add_argument("--all", action="store_true", help="Clear all entries (CAREFUL!)")
    
    args = parser.parse_args()
    
    if args.all:
        logger.warning("=" * 70)
        logger.warning("⚠️  WARNING: About to delete ALL IMAP database entries!")
        logger.warning("=" * 70)
        confirm = input("Type 'YES' to confirm: ").strip()
        if confirm != "YES":
            logger.info("❌ Operation cancelled")
            sys.exit(1)
        
        result = clear_imap_database_entries(user_id=None)
        
    elif args.user:
        result = clear_imap_database_entries(user_id=args.user)
        
    else:
        parser.print_help()
        sys.exit(1)
    
    # Print result
    print("\n" + "=" * 70)
    print(f"Result: {result['message']}")
    print(f"Deleted: {result['deleted']} entries")
    print(f"Success: {result['success']}")
    print(f"Timestamp: {result['timestamp']}")
    print("=" * 70)
    
    sys.exit(0 if result['success'] else 1)
