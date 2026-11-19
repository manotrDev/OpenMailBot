#!/usr/bin/env python3
"""
Simple CLI script to retrieve stored labels for a user by username/email.

Usage:
    python get_user_labels.py user@example.com
    python get_user_labels.py  # Interactive mode
"""

import sys
import os
import sqlite3
from pathlib import Path
from datetime import datetime

# Run as a script from backend/: make the repo root importable for agent.*
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent.sqlite_db import connect

# Base data directory
from agent.data_paths import DATA_DIR as BASE_DATA_DIR


def normalize_thread_id(thread_id: str) -> str:
    """Normalize thread_id to lowercase and strip whitespace."""
    return str(thread_id).lower().strip() if thread_id else thread_id


def get_user_labels(user_id: str) -> list:
    """
    Retrieve all labels for a user from SQLite database.
    
    Args:
        user_id: User email or unique identifier
        
    Returns:
        List of label records (thread_id, label, created_at, updated_at)
    """
    user_db = os.path.join(BASE_DATA_DIR, user_id, "sql_data", "chat_thread_processing.db")
    
    if not os.path.exists(user_db):
        print(f"❌ No database found for user: {user_id}")
        print(f"   Expected location: {user_db}")
        return []
    
    try:
        with connect(user_db, create_dirs=False) as conn:
            cursor = conn.cursor()

            # Check if table exists
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='email_labels'")
            if not cursor.fetchone():
                print(f"❌ No 'email_labels' table found for user: {user_id}")
                return []

            # Fetch all labels
            cursor.execute('''
                SELECT thread_id, label, last_process_message_id, created_at, updated_at
                FROM email_labels
                WHERE user_id = ?
                ORDER BY updated_at DESC
            ''', (user_id,))

            rows = cursor.fetchall()
        
        if not rows:
            print(f"ℹ️  No labels found for user: {user_id}")
            return []
        
        return rows
        
    except sqlite3.Error as e:
        print(f"❌ Database error: {e}")
        return []
    except Exception as e:
        print(f"❌ Error: {e}")
        return []


def display_labels(user_id: str, labels: list):
    """Display labels in a formatted table."""
    if not labels:
        return
    
    print(f"\n{'='*100}")
    print(f"📧 LABELS FOR USER: {user_id}")
    print(f"{'='*100}\n")
    
    # Print headers
    print(f"{'Thread ID':<35} | {'Label':<15} | {'Last Message ID':<30} | {'Created':<12} | {'Updated':<12}")
    print("-" * 100)
    
    # Print each label row
    for thread_id, label, msg_id, created_at, updated_at in labels:
        thread_display = thread_id[:32] + "..." if len(thread_id) > 32 else thread_id
        msg_id_display = (msg_id[:27] + "...") if msg_id and len(msg_id) > 27 else (msg_id or "—")
        created_display = created_at.split('T')[0] if created_at else "—"
        updated_display = updated_at.split('T')[0] if updated_at else "—"
        
        print(f"{thread_display:<35} | {label:<15} | {msg_id_display:<30} | {created_display:<12} | {updated_display:<12}")
    
    print("-" * 100)
    print(f"\n✅ Total: {len(labels)} labels found\n")


def summary_stats(labels: list):
    """Show summary statistics of labels."""
    if not labels:
        return
    
    label_counts = {}
    for _, label, *_ in labels:
        label_counts[label] = label_counts.get(label, 0) + 1
    
    print(f"\n{'='*100}")
    print("📊 LABEL STATISTICS")
    print(f"{'='*100}\n")
    
    print(f"{'Label':<20} | {'Count':<10}")
    print("-" * 32)
    
    # Sort by count (descending)
    for label, count in sorted(label_counts.items(), key=lambda x: x[1], reverse=True):
        print(f"{label:<20} | {count:<10}")
    
    print("-" * 32)
    print()


def main():
    """Main entry point."""
    print("\n" + "="*100)
    print("🏷️  EMAIL LABEL RETRIEVER")
    print("="*100 + "\n")
    
    # Get user ID from command-line argument or prompt
    user_id = None
    
    if len(sys.argv) > 1:
        user_id = sys.argv[1].strip()
    else:
        # Interactive mode
        user_id = input("Enter username/email: ").strip()
    
    if not user_id:
        print("❌ Error: Username cannot be empty")
        sys.exit(1)
    
    # Retrieve and display labels
    labels = get_user_labels(user_id)
    
    if labels:
        display_labels(user_id, labels)
        summary_stats(labels)
    
    print()


if __name__ == "__main__":
    main()
