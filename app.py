import os
import sqlite3
import json
import time
import random
import string
from datetime import datetime, timedelta, timezone
from flask import Flask, request, session, redirect, url_for, render_template_string, jsonify, flash
from werkzeug.security import check_password_hash

ADMIN_USER_HASH = 'scrypt:32768:8:1$DY3lShSP5RscCd7a$35f5f3184cb15c2a542089f0e10470a1fa5b00e5701a5dff5ef7871a58a2cdc2094c22cf4d6b5f1fff890a888163ea5b174dcd0b5c2ccf4830dc0162c01893e1'
ADMIN_PASS_HASH = 'scrypt:32768:8:1$7OdPHSTUidZN8SSD$e67b2fce64b858e4ae42e1c3bf0fa1eab5fc161050c1d6ac92e65175e424967742ad73d7077969547358070598f86677da3fc8e6d1e96f8129f9445b60d148c0'
ADMIN_KEY_HASH = 'scrypt:32768:8:1$iFL8asFNsnds2YlG$e61de66465528811d8059f61a1a66ab10cca698f439b1c39b27b12aed069691a7982936ea6d27f6c7d9f91e684d5c0fc9674811a4aae052bbefbec733a5a407e'

# Try importing psycopg2 for Vercel Postgres; pass if not found (local use)
try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None

# Configuration
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', os.urandom(24))
app.permanent_session_lifetime = timedelta(hours=1)
DB_FILE = 'anonchat.db'

# --- Security / Rate Limiting (In-Memory) ---
RATE_LIMITS = {}

def check_rate_limit(ident, action, limit, window):
    """Returns True if allowed, False if limit exceeded."""
    now = time.time()
    if ident not in RATE_LIMITS: RATE_LIMITS[ident] = {}
    if action not in RATE_LIMITS[ident]: RATE_LIMITS[ident][action] = []
    
    timestamps = [t for t in RATE_LIMITS[ident][action] if now - t < window]
    RATE_LIMITS[ident][action] = timestamps
    
    if len(timestamps) >= limit: return False
    RATE_LIMITS[ident][action].append(now)
    return True

# --- Database Wrapper (SQLite + Postgres) ---
def get_db_connection():
    if os.environ.get('POSTGRES_URL'):
        if not psycopg2: raise ImportError("psycopg2 is required for Vercel")
        conn = psycopg2.connect(os.environ['POSTGRES_URL'])
        return conn, 'postgres'
    else:
        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row
        return conn, 'sqlite'

def execute_query(query, args=(), fetch_one=False, fetch_all=False):
    conn, db_type = get_db_connection()
    result = None
    try:
        if db_type == 'postgres':
            cur = conn.cursor(cursor_factory=RealDictCursor)
            query = query.replace('?', '%s')
        else:
            cur = conn.cursor()

        cur.execute(query, args)
        
        if fetch_one:
            res = cur.fetchone()
            result = dict(res) if res else None
        elif fetch_all:
            res = cur.fetchall()
            result = [dict(row) for row in res]
        else:
            conn.commit()
    except Exception as e:
        print(f"Database Error: {e}")
        if not fetch_one and not fetch_all:
            conn.rollback()
    finally:
        conn.close()
    return result

def init_db():
    conn, db_type = get_db_connection()
    try:
        cur = conn.cursor()
        pk_type = "SERIAL PRIMARY KEY" if db_type == 'postgres' else "INTEGER PRIMARY KEY AUTOINCREMENT"
        ts_type = "TIMESTAMP" if db_type == 'postgres' else "DATETIME"
        
        # Table: Rooms
        cur.execute(f'''
            CREATE TABLE IF NOT EXISTS rooms (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # Table: Messages
        cur.execute(f'''
            CREATE TABLE IF NOT EXISTS messages (
                id {pk_type},
                username TEXT NOT NULL,
                content TEXT NOT NULL,
                room_code TEXT,
                timestamp {ts_type} DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Table: Active Users (For unique usernames)
        cur.execute(f'''
            CREATE TABLE IF NOT EXISTS active_users (
                username TEXT PRIMARY KEY,
                last_seen {ts_type} DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        conn.commit()
    except Exception as e:
        print(f"DB Init Error: {e}")
    finally:
        conn.close()

def cleanup_data():
    """
    1. Delete messages older than 1 hour.
    2. Delete inactive users (inactive > 2 mins) to free up usernames.
    """
    one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    two_mins_ago = datetime.now(timezone.utc) - timedelta(minutes=2)
    
    execute_query("DELETE FROM messages WHERE timestamp < ?", (one_hour_ago,))
    execute_query("DELETE FROM rooms WHERE created_at < ?", (one_hour_ago,))
    execute_query("DELETE FROM active_users WHERE last_seen < ?", (two_mins_ago,))

def update_user_presence(username):
    """Updates last_seen for a user. If not exists (shouldn't happen if logged in), re-inserts."""
    now = datetime.now(timezone.utc)
    # Try update first
    conn, db_type = get_db_connection()
    try:
        if db_type == 'postgres':
            cur = conn.cursor()
            cur.execute("UPDATE active_users SET last_seen = %s WHERE username = %s", (now, username))
            if cur.rowcount == 0:
                cur.execute("INSERT INTO active_users (username, last_seen) VALUES (%s, %s) ON CONFLICT (username) DO UPDATE SET last_seen = %s", (username, now, now))
        else:
            cur = conn.cursor()
            cur.execute("UPDATE active_users SET last_seen = ? WHERE username = ?", (now, username))
            if cur.rowcount == 0:
                cur.execute("INSERT OR REPLACE INTO active_users (username, last_seen) VALUES (?, ?)", (username, now))
        conn.commit()
    finally:
        conn.close()

def get_active_user_count():
    """Count users active in last 30 seconds."""
    thirty_sec_ago = datetime.now(timezone.utc) - timedelta(seconds=30)
    res = execute_query("SELECT COUNT(*) as count FROM active_users WHERE last_seen > ?", (thirty_sec_ago,), fetch_one=True)
    return res['count'] if res else 0

# Initialize DB on load
init_db()

# --- Frontend Template ---
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AnonHere</title>
    <link rel="icon" type="image/x-icon" href="{{ url_for('static', filename='favicon.ico') }}">
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body { background-color: #000000; color: #ffffff; font-family: 'Courier New', monospace; }
        .scrollbar-hide::-webkit-scrollbar { display: none; }
        .scrollbar-hide { -ms-overflow-style: none; scrollbar-width: none; }
        .neon-text { text-shadow: 0 0 5px rgba(255, 255, 255, 0.7); }
        .msg-bubble { animation: fadeIn 0.3s ease-out; }
        @keyframes fadeIn { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: translateY(0); } }
        ::selection { background: #ffffff; color: #000000; }
        .shake { animation: shake 0.5s cubic-bezier(.36,.07,.19,.97) both; }
        @keyframes shake { 10%, 90% { transform: translate3d(-1px, 0, 0); } 20%, 80% { transform: translate3d(2px, 0, 0); } 30%, 50%, 70% { transform: translate3d(-4px, 0, 0); } 40%, 60% { transform: translate3d(4px, 0, 0); } }
    </style>
</head>
<body class="h-screen flex flex-col items-center justify-center {{ 'p-4' if not session.get('username') or not session.get('room_type') else '' }}">

    <!-- Login View -->
    {% if not session.get('username') %}
    <div class="max-w-md w-full bg-black p-8 border border-white shadow-[0_0_15px_rgba(255,255,255,0.2)]">
        <h1 class="text-3xl font-bold text-center mb-2 text-white neon-text tracking-tighter">ANON_HERE</h1>
        <p class="text-gray-400 text-center mb-6 text-xs uppercase tracking-widest">Ephemeral. Encrypted. Void.</p>
        
        {% if get_flashed_messages() %}
        <div class="mb-4 text-center">
            <div class="text-red-500 text-xs border border-red-500 p-2 uppercase tracking-widest shake">
                {{ get_flashed_messages()[0] }}
            </div>
        </div>
        {% endif %}

        <form action="/login" method="POST" class="space-y-4">
            <div>
                <label class="block text-[12px] uppercase tracking-widest text-gray-500 mb-1">Identity</label>
                <input type="text" name="username" placeholder="NAME" required maxlength="15"
                    class="w-full bg-black border border-gray-600 text-white p-3 rounded-none focus:outline-none focus:border-white transition font-mono uppercase">
            </div>
            <button type="submit" class="w-full bg-white hover:bg-gray-200 text-black font-bold py-3 rounded-none uppercase tracking-widest transition duration-200 border border-white">
                Enter
            </button>
        </form>
    </div>
    <script>
        (function() {
            const hash = window.location.hash || '';
            const match = hash.match(/[#&]k=([^&]+)/);
            if (match) {
                sessionStorage.setItem('e2ee_invite_key', decodeURIComponent(match[1]));
            }
        })();
    </script>

    <!-- Lobby View -->
    {% elif not session.get('room_type') %}
    <div class="max-w-md w-full bg-black p-8 border border-white shadow-[0_0_15px_rgba(255,255,255,0.2)]">
        <h1 class="text-xl font-bold text-center mb-2 text-white tracking-widest uppercase">AnonHere</h1>
        <p class="text-gray-400 text-center mb-6 text-[12px] uppercase tracking-widest">Logged in as: <span class="text-white">{{ session['username'] }}</span></p>
        
        {% if get_flashed_messages() %}
        <div class="mb-4 text-center">
            <div class="text-red-500 text-xs border border-red-500 p-2 uppercase tracking-widest shake">
                {{ get_flashed_messages()[0] }}
            </div>
        </div>
        {% endif %}

        <div class="space-y-6">
            <a href="/join_global" class="block w-full text-center bg-transparent hover:bg-white hover:text-black border border-white text-white py-3 transition uppercase tracking-widest text-sm">
                Enter Global
            </a>

            <div class="border-t border-gray-800"></div>

            <form action="/create_room" method="POST" id="create-room-form" class="space-y-2">
                <label class="block text-[12px] uppercase tracking-widest text-gray-500">Create Private Room (E2EE)</label>
                <div class="flex space-x-2">
                    <input type="text" name="room_name" placeholder="ROOM NAME" required
                        class="flex-1 bg-black border border-gray-600 text-white p-2 text-sm focus:border-white outline-none uppercase font-mono">
                    <button type="submit" class="bg-gray-800 hover:bg-white hover:text-black border border-gray-600 hover:border-white text-white px-4 text-xs uppercase tracking-widest transition">
                        CREATE
                    </button>
                </div>
                <input type="password" id="create-room-key" placeholder="E2EE PASSPHRASE (AUTO-GENERATED IF EMPTY)" autocomplete="new-password"
                    class="w-full bg-black border border-gray-800 text-white p-2 text-xs focus:border-white outline-none font-mono">
            </form>

            <div class="border-t border-gray-800"></div>

            <form action="/join_room" method="POST" id="join-room-form" class="space-y-2">
                <label class="block text-[12px] uppercase tracking-widest text-gray-500">Join Room</label>
                <div class="flex space-x-2">
                    <input type="text" name="room_code" id="join-room-code" placeholder="CODE (e.g. ABCD)" required maxlength="4" pattern="[A-Za-z]{4}"
                        class="flex-1 bg-black border border-gray-600 text-white p-2 text-sm focus:border-white outline-none font-mono uppercase">
                    <button type="submit" class="bg-gray-800 hover:bg-white hover:text-black border border-gray-600 hover:border-white text-white px-4 text-xs uppercase tracking-widest transition">
                        JOIN
                    </button>
                </div>
                <input type="password" id="join-room-key" placeholder="E2EE KEY / PASSPHRASE (OPTIONAL IF USING LINK)" autocomplete="off"
                    class="w-full bg-black border border-gray-800 text-white p-2 text-xs focus:border-white outline-none font-mono">
            </form>
            
            <a href="/logout" onclick="Object.keys(sessionStorage).filter(k => k.startsWith('e2ee_')).forEach(k => sessionStorage.removeItem(k));" class="block text-center text-xs text-red-500 hover:text-red-400 uppercase tracking-widest mt-4">[ DISCONNECT ]</a>
        </div>
    </div>
    <script>
        (function() {
            const hash = window.location.hash || '';
            const match = hash.match(/[#&]k=([^&]+)/);
            if (match) {
                sessionStorage.setItem('e2ee_invite_key', decodeURIComponent(match[1]));
            }
            const createForm = document.getElementById('create-room-form');
            if (createForm) {
                createForm.addEventListener('submit', () => {
                    const keyInput = document.getElementById('create-room-key');
                    let secret = keyInput ? keyInput.value.trim() : '';
                    if (!secret) {
                        const bytes = new Uint8Array(24);
                        crypto.getRandomValues(bytes);
                        secret = btoa(String.fromCharCode(...bytes)).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
                    }
                    sessionStorage.setItem('e2ee_pending_key', secret);
                });
            }
            const joinForm = document.getElementById('join-room-form');
            if (joinForm) {
                joinForm.addEventListener('submit', () => {
                    const code = (document.getElementById('join-room-code')?.value || '').trim().toUpperCase();
                    const secret = (document.getElementById('join-room-key')?.value || '').trim();
                    if (code && secret) {
                        sessionStorage.setItem('e2ee_key_' + code, secret);
                    }
                });
            }
        })();
    </script>
    
    <!-- Chat View -->
    {% else %}
    <div class="w-full h-full flex flex-col bg-black overflow-hidden border-x border-white/10">
        <div class="bg-black p-4 border-b border-white flex justify-between items-center">
            <div class="flex flex-col">
                <div class="flex items-center space-x-2">
                    <div class="w-2 h-2 bg-white animate-pulse"></div>
                    <h1 class="font-bold text-white tracking-widest uppercase text-sm">
                        {% if session.get('room_code') %}SECURE // {{ session['room_name'] }}{% else %}ANON_HERE // GLOBAL{% endif %}
                    </h1>
                </div>
                <div class="flex flex-wrap gap-x-4 gap-y-1 mt-1 items-center">
                    {% if session.get('room_code') %}
                    <span class="text-[12px] text-gray-500 uppercase tracking-widest">FREQ CODE: <span class="text-white border border-gray-700 px-1">{{ session['room_code'] }}</span></span>
                    {% endif %}
                    <span class="text-[12px] text-gray-500 uppercase tracking-widest">ACTIVE NODES: <span id="node-count" class="text-white">1</span></span>
                    <button type="button" id="e2ee-badge" onclick="toggleKeyPanel()" class="text-[11px] uppercase tracking-widest border px-1.5 py-0.5 transition border-gray-700 text-gray-400 hover:border-white hover:text-white">
                        [E2EE: INIT]
                    </button>
                    {% if session.get('room_code') %}
                    <button type="button" id="copy-invite-btn" onclick="copyInviteLink()" class="text-[11px] text-gray-400 hover:text-white uppercase tracking-widest border border-gray-700 hover:border-white px-1.5 py-0.5 transition">
                        [COPY INVITE]
                    </button>
                    {% endif %}
                </div>
            </div>
            <div class="flex items-center space-x-4">
                <span class="text-[12px] text-gray-400 uppercase tracking-wider hidden sm:inline">Node: <span class="text-white">{{ session['username'] }}</span></span>
                <a href="/leave_room" class="text-[12px] text-gray-500 hover:text-white uppercase tracking-wider border border-gray-800 px-2 py-1 hover:border-white transition">[EXIT NET]</a>
            </div>
        </div>

        <div id="e2ee-key-panel" class="hidden bg-black border-b border-gray-800 p-3">
            <form id="e2ee-key-form" class="flex flex-col sm:flex-row gap-2 items-stretch sm:items-center max-w-3xl mx-auto">
                <span class="text-[11px] text-gray-400 uppercase tracking-widest whitespace-nowrap">E2EE KEY:</span>
                <input type="password" id="e2ee-key-input" placeholder="ENTER PASSPHRASE TO ENCRYPT / DECRYPT..." autocomplete="off"
                    class="flex-1 bg-black border border-gray-600 text-white px-3 py-1.5 text-xs focus:border-white outline-none font-mono">
                <div class="flex gap-2">
                    <button type="submit" class="bg-white hover:bg-gray-200 text-black px-4 py-1.5 text-xs font-bold uppercase tracking-widest transition">SET KEY</button>
                    {% if not session.get('room_code') %}
                    <button type="button" onclick="clearGlobalKey()" class="border border-gray-700 hover:border-red-500 text-gray-400 hover:text-red-400 px-3 py-1.5 text-xs uppercase tracking-widest transition">DISABLE</button>
                    {% endif %}
                </div>
            </form>
        </div>

        <div id="message-container" class="flex-1 overflow-y-auto p-4 space-y-4 scrollbar-hide">
            <div class="text-center py-10 text-gray-600 text-xs font-mono uppercase tracking-widest">Awaiting encrypted transmission...</div>
        </div>

        <div class="bg-black p-4 border-t border-white">
            <form id="chat-form" class="flex space-x-2">
                <input type="text" id="msg-input" placeholder="ENTER MESSAGE..." required autocomplete="off"
                    class="flex-1 bg-black border border-gray-600 text-white p-3 rounded-none focus:border-white focus:ring-0 outline-none font-mono">
                <button type="submit" id="send-btn" class="bg-white hover:bg-gray-200 text-black px-6 py-2 rounded-none font-bold uppercase tracking-widest transition">SEND</button>
            </form>
            <div id="status-msg" class="text-[12px] text-gray-600 mt-2 text-center uppercase tracking-widest">Message vanishes in 1hr.</div>
        </div>
    </div>

    <script>
        const container = document.getElementById('message-container');
        const form = document.getElementById('chat-form');
        const input = document.getElementById('msg-input');
        const sendBtn = document.getElementById('send-btn');
        const statusMsg = document.getElementById('status-msg');
        const nodeCount = document.getElementById('node-count');
        const e2eeBadge = document.getElementById('e2ee-badge');
        const keyPanel = document.getElementById('e2ee-key-panel');
        const keyForm = document.getElementById('e2ee-key-form');
        const keyInput = document.getElementById('e2ee-key-input');

        const currentUser = "{{ session['username'] }}";
        const roomCode = "{{ session.get('room_code') or '' }}";
        const isPrivateRoom = Boolean(roomCode);
        const E2EE_PREFIX = "E2EE:v1:";

        let activeSecret = null;
        let activeCryptoKey = null;

        function scrollToBottom() { container.scrollTop = container.scrollHeight; }

        function escapeHtml(text) {
            if (!text) return text;
            return text
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;")
                .replace(/'/g, "&#039;");
        }

        function toBase64Url(uint8) {
            let bin = '';
            for (let i = 0; i < uint8.length; i++) bin += String.fromCharCode(uint8[i]);
            return btoa(bin).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
        }

        function fromBase64Url(str) {
            let b64 = str.replace(/-/g, '+').replace(/_/g, '/');
            while (b64.length % 4) b64 += '=';
            const bin = atob(b64);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            return bytes;
        }

        async function deriveRoomKey(secret) {
            if (!secret || !window.crypto || !window.crypto.subtle) return null;
            const enc = new TextEncoder();
            const keyMaterial = await window.crypto.subtle.importKey(
                'raw',
                enc.encode(secret),
                { name: 'PBKDF2' },
                false,
                ['deriveKey']
            );
            const scope = isPrivateRoom ? ('room:' + roomCode) : 'global';
            return await window.crypto.subtle.deriveKey(
                {
                    name: 'PBKDF2',
                    salt: enc.encode('AnonHere-E2EE-v1-' + scope),
                    iterations: 100000,
                    hash: 'SHA-256'
                },
                keyMaterial,
                { name: 'AES-GCM', length: 256 },
                false,
                ['encrypt', 'decrypt']
            );
        }

        async function encryptPayload(plaintext) {
            if (!activeCryptoKey) return plaintext;
            const iv = window.crypto.getRandomValues(new Uint8Array(12));
            const encoded = new TextEncoder().encode(plaintext);
            const cipherBuf = await window.crypto.subtle.encrypt(
                { name: 'AES-GCM', iv: iv },
                activeCryptoKey,
                encoded
            );
            return `${E2EE_PREFIX}${toBase64Url(iv)}:${toBase64Url(new Uint8Array(cipherBuf))}`;
        }

        async function decryptPayload(payload) {
            if (typeof payload !== 'string' || !payload.startsWith(E2EE_PREFIX)) {
                return { text: payload, encrypted: false, locked: false };
            }
            if (!activeCryptoKey) {
                return { text: '[ENCRYPTED TRANSMISSION // KEY REQUIRED]', encrypted: true, locked: true };
            }
            try {
                const rest = payload.slice(E2EE_PREFIX.length);
                const parts = rest.split(':');
                if (parts.length !== 2) throw new Error('Malformed ciphertext');
                const iv = fromBase64Url(parts[0]);
                const ct = fromBase64Url(parts[1]);
                const plainBuf = await window.crypto.subtle.decrypt(
                    { name: 'AES-GCM', iv: iv },
                    activeCryptoKey,
                    ct
                );
                return { text: new TextDecoder().decode(plainBuf), encrypted: true, locked: false };
            } catch (e) {
                return { text: '[ENCRYPTED TRANSMISSION // INVALID KEY]', encrypted: true, locked: true };
            }
        }

        function updateE2EEUI() {
            if (!window.crypto || !window.crypto.subtle) {
                e2eeBadge.textContent = '[E2EE: HTTPS REQUIRED]';
                e2eeBadge.className = 'text-[11px] uppercase tracking-widest border px-1.5 py-0.5 border-red-700 text-red-500';
                return;
            }
            if (activeCryptoKey) {
                e2eeBadge.textContent = '[E2EE: AES-256-GCM]';
                e2eeBadge.className = 'text-[11px] uppercase tracking-widest border px-1.5 py-0.5 transition border-white text-white';
                input.disabled = false;
                sendBtn.disabled = false;
                input.placeholder = 'ENTER ENCRYPTED MESSAGE...';
            } else if (isPrivateRoom) {
                e2eeBadge.textContent = '[E2EE: LOCKED]';
                e2eeBadge.className = 'text-[11px] uppercase tracking-widest border px-1.5 py-0.5 transition border-red-500 text-red-500';
                input.disabled = true;
                sendBtn.disabled = true;
                input.placeholder = 'ENTER E2EE KEY ABOVE TO UNLOCK ROOM...';
                keyPanel.classList.remove('hidden');
            } else {
                e2eeBadge.textContent = '[E2EE: OFF]';
                e2eeBadge.className = 'text-[11px] uppercase tracking-widest border px-1.5 py-0.5 transition border-gray-700 text-gray-400 hover:border-white hover:text-white';
                input.disabled = false;
                sendBtn.disabled = false;
                input.placeholder = 'ENTER MESSAGE...';
            }
        }

        async function setSecret(secret) {
            activeSecret = secret || null;
            activeCryptoKey = activeSecret ? await deriveRoomKey(activeSecret) : null;
            const storageKey = isPrivateRoom ? ('e2ee_key_' + roomCode) : 'e2ee_global_key';
            if (activeSecret) {
                sessionStorage.setItem(storageKey, activeSecret);
            } else {
                sessionStorage.removeItem(storageKey);
            }
            updateE2EEUI();
            container.dataset.hash = '';
            fetchMessages();
        }

        function toggleKeyPanel() {
            keyPanel.classList.toggle('hidden');
            if (!keyPanel.classList.contains('hidden')) {
                keyInput.value = activeSecret || '';
                keyInput.focus();
            }
        }

        function clearGlobalKey() {
            keyPanel.classList.add('hidden');
            setSecret(null);
        }

        async function copyInviteLink() {
            if (!isPrivateRoom) return;
            if (!activeSecret) {
                statusMsg.textContent = "SET AN E2EE KEY BEFORE SHARING INVITE.";
                statusMsg.classList.add('text-red-500');
                return;
            }
            const url = `${window.location.origin}/join/${roomCode}#k=${encodeURIComponent(activeSecret)}`;
            try {
                await navigator.clipboard.writeText(url);
                const btn = document.getElementById('copy-invite-btn');
                if (btn) {
                    const orig = btn.textContent;
                    btn.textContent = '[COPIED]';
                    setTimeout(() => btn.textContent = orig, 1500);
                }
            } catch (e) {
                prompt('COPY INVITE LINK:', url);
            }
        }

        keyForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const val = keyInput.value.trim();
            if (isPrivateRoom && !val) return;
            keyPanel.classList.add('hidden');
            await setSecret(val || null);
        });

        async function initE2EE() {
            let secret = null;
            const hash = window.location.hash || '';
            const match = hash.match(/[#&]k=([^&]+)/);
            if (match) {
                secret = decodeURIComponent(match[1]);
                history.replaceState(null, '', window.location.pathname + window.location.search);
            } else if (isPrivateRoom) {
                secret = sessionStorage.getItem('e2ee_pending_key')
                    || sessionStorage.getItem('e2ee_invite_key')
                    || sessionStorage.getItem('e2ee_key_' + roomCode);
                sessionStorage.removeItem('e2ee_pending_key');
                sessionStorage.removeItem('e2ee_invite_key');
            } else {
                secret = sessionStorage.getItem('e2ee_global_key');
            }
            await setSecret(secret);
        }

        async function deleteMessage(id) {
            if(!confirm("DELETE TRANSMISSION PERMANENTLY?")) return;
            try {
                const res = await fetch(`/api/messages/${id}`, { method: 'DELETE' });
                if(res.ok) fetchMessages();
            } catch(e) { console.error(e); }
        }

        async function fetchMessages() {
            try {
                const response = await fetch('/api/messages');
                if (response.status === 429) return; 
                const data = await response.json();
                const messages = data.messages;
                
                if (data.active_count !== undefined && nodeCount) nodeCount.textContent = data.active_count;
                
                const currentContent = messages.map(msg => msg.id).join(',') + '|' + (activeSecret || '');
                if (container.dataset.hash !== currentContent) {
                    container.dataset.hash = currentContent;
                    if(messages.length === 0) {
                        container.innerHTML = '<div class="text-center py-10 text-gray-600 text-xs font-mono uppercase tracking-widest">Signal Silence.</div>';
                        return;
                    }
                    const rendered = await Promise.all(messages.map(async msg => {
                        const isMe = msg.username === currentUser;
                        let ts = msg.timestamp;
                        if (!ts.endsWith('Z') && !ts.includes('+')) ts += 'Z';
                        
                        const dateObj = new Date(ts);
                        const timeStr = dateObj.toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
                        
                        const decrypted = await decryptPayload(msg.content);
                        const e2eeTag = decrypted.encrypted ? `<span class="ml-1 text-[10px] ${decrypted.locked ? 'text-red-500' : 'text-gray-400'}">[E2EE]</span>` : '';
                        const deleteBtn = isMe ? `<button onclick="deleteMessage(${msg.id})" class="ml-2 text-red-500 hover:text-red-300 text-[12px] border border-red-900 px-1 hover:border-red-500 transition uppercase">[DEL]</button>` : '';
                        const bubbleStyle = decrypted.locked
                            ? 'bg-black text-gray-500 border border-gray-700 italic'
                            : (isMe ? 'bg-white text-black border border-white' : 'bg-black text-white border border-white');

                        return `
                            <div class="flex flex-col ${isMe ? 'items-end' : 'items-start'} msg-bubble group">
                                <div class="text-[12px] text-gray-500 mb-1 px-1 font-mono uppercase flex items-center">
                                    ${isMe ? 'YOU' : escapeHtml(msg.username)} <span class="text-gray-700 mx-1">|</span> ${timeStr} ${e2eeTag} ${deleteBtn}
                                </div>
                                <div class="${bubbleStyle} max-w-[80%] px-4 py-2 rounded-none shadow-none text-sm break-words font-mono">
                                    ${escapeHtml(decrypted.text)}
                                </div>
                            </div>
                        `;
                    }));
                    container.innerHTML = rendered.join('');
                    scrollToBottom();
                }
            } catch (e) { console.error("Connection lost...", e); }
        }

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const plaintext = input.value;
            if (!plaintext) return;
            if (isPrivateRoom && !activeCryptoKey) {
                keyPanel.classList.remove('hidden');
                keyInput.focus();
                return;
            }
            input.value = ''; 
            statusMsg.textContent = "Each message vanishes 1h after sending.";
            statusMsg.classList.remove('text-red-500');

            const payload = await encryptPayload(plaintext);
            const res = await fetch('/api/messages', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ content: payload })
            });
            if (res.status === 429) {
                statusMsg.textContent = "SLOW DOWN // TRANSMISSION RATE EXCEEDED";
                statusMsg.classList.add('text-red-500', 'shake');
                setTimeout(() => statusMsg.classList.remove('shake'), 500);
            }
            fetchMessages(); 
        });

        initE2EE().then(() => {
            setInterval(fetchMessages, 2000);
        });
    </script>
    {% endif %}
</body>
</html>
"""

# --- Admin Frontend Template ---
ADMIN_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AnonHere - Admin</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body { background-color: #000000; color: #ffffff; font-family: 'Courier New', monospace; }
        .neon-text { text-shadow: 0 0 5px rgba(255, 255, 255, 0.7); }
        ::selection { background: #ffffff; color: #000000; }
        .shake { animation: shake 0.5s cubic-bezier(.36,.07,.19,.97) both; }
        @keyframes shake { 10%, 90% { transform: translate3d(-1px, 0, 0); } 20%, 80% { transform: translate3d(2px, 0, 0); } 30%, 50%, 70% { transform: translate3d(-4px, 0, 0); } 40%, 60% { transform: translate3d(4px, 0, 0); } }
    </style>
</head>
<body class="h-screen flex flex-col items-center justify-center p-4">

    {% if not session.get('admin_logged_in') %}
    <!-- Admin Login View -->
    <div class="max-w-md w-full bg-black p-8 border border-white shadow-[0_0_15px_rgba(255,255,255,0.2)]">
        <h1 class="text-3xl font-bold text-center mb-2 text-white neon-text tracking-tighter">RESTRICTED_ACCESS</h1>
        <p class="text-gray-400 text-center mb-6 text-xs uppercase tracking-widest">Administrator Only.</p>
        
        {% if get_flashed_messages() %}
        <div class="mb-4 text-center">
            <div class="text-red-500 text-xs border border-red-500 p-2 uppercase tracking-widest shake">
                {{ get_flashed_messages()[0] }}
            </div>
        </div>
        {% endif %}

        <form action="/admin/login" method="POST" class="space-y-4">
            <div>
                <label class="block text-[12px] uppercase tracking-widest text-gray-500 mb-1">Username</label>
                <input type="text" name="admin_username" required
                    class="w-full bg-black border border-gray-600 text-white p-3 rounded-none focus:outline-none focus:border-white transition font-mono">
            </div>
            <div>
                <label class="block text-[12px] uppercase tracking-widest text-gray-500 mb-1">Password</label>
                <input type="password" name="admin_password" required
                    class="w-full bg-black border border-gray-600 text-white p-3 rounded-none focus:outline-none focus:border-white transition font-mono">
            </div>
            <div>
                <label class="block text-[12px] uppercase tracking-widest text-gray-500 mb-1">Secret Key</label>
                <input type="password" name="admin_key" required
                    class="w-full bg-black border border-gray-600 text-white p-3 rounded-none focus:outline-none focus:border-white transition font-mono">
            </div>
            <button type="submit" class="w-full bg-white hover:bg-gray-200 text-black font-bold py-3 rounded-none uppercase tracking-widest transition duration-200 border border-white">
                Authenticate
            </button>
        </form>
        <a href="/" class="block text-center text-xs text-gray-500 hover:text-white uppercase tracking-widest mt-6 transition">[ BACK TO PORTAL ]</a>
    </div>

    {% else %}
    <!-- Admin Dashboard View -->
    <div class="max-w-5xl w-full h-full md:h-auto md:max-h-[90vh] flex flex-col bg-black border border-white shadow-[0_0_15px_rgba(255,255,255,0.2)] overflow-hidden">
        <div class="bg-black p-4 border-b border-white flex justify-between items-center shrink-0">
            <h1 class="font-bold text-white tracking-widest uppercase text-sm flex items-center">
                <div class="w-2 h-2 bg-red-500 animate-pulse mr-2"></div> OVERSEER DASHBOARD
            </h1>
            <div class="flex items-center space-x-4">
                <a href="/" class="text-[12px] text-gray-500 hover:text-white uppercase tracking-wider border border-gray-800 px-2 py-1 hover:border-white transition">[HOME]</a>
                <a href="/admin/logout" class="text-[12px] text-red-500 hover:text-red-400 uppercase tracking-wider border border-red-900 px-2 py-1 hover:border-red-500 transition">[TERMINATE SESSION]</a>
            </div>
        </div>

        <div class="p-6 flex-1 overflow-y-auto scrollbar-hide">
            <div class="grid grid-cols-1 md:grid-cols-3 gap-4 mb-8">
                <div class="border border-gray-600 p-4 text-center">
                    <p class="text-[12px] text-gray-500 uppercase tracking-widest mb-1">Total Users</p>
                    <p class="text-3xl text-white font-bold">{{ stats.user_count }}</p>
                </div>
                <div class="border border-gray-600 p-4 text-center">
                    <p class="text-[12px] text-gray-500 uppercase tracking-widest mb-1">Active Rooms</p>
                    <p class="text-3xl text-white font-bold">{{ stats.room_count }}</p>
                </div>
                <div class="border border-gray-600 p-4 text-center">
                    <p class="text-[12px] text-gray-500 uppercase tracking-widest mb-1">Total Messages</p>
                    <p class="text-3xl text-white font-bold">{{ stats.message_count }}</p>
                </div>
            </div>

            <h2 class="text-xs text-white uppercase tracking-widest mb-4 border-b border-gray-800 pb-2">Active Private Rooms</h2>
            
            {% if rooms %}
            <div class="overflow-x-auto mb-8">
                <table class="w-full text-left text-xs">
                    <thead>
                        <tr class="text-gray-500 border-b border-gray-800 tracking-widest uppercase">
                            <th class="p-2 font-normal">Code</th>
                            <th class="p-2 font-normal">Name</th>
                            <th class="p-2 font-normal whitespace-nowrap">Created At</th>
                            <th class="p-2 font-normal">Messages</th>
                            <th class="p-2 font-normal text-right">Action</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for room in rooms %}
                        <tr class="border-b border-gray-800 hover:bg-gray-900 transition">
                            <td class="p-2 text-white font-bold">{{ room.code }}</td>
                            <td class="p-2 text-gray-300">{{ room.name }}</td>
                            <td class="p-2 text-gray-500 whitespace-nowrap">{{ room.created_at }}</td>
                            <td class="p-2 text-gray-400">{{ room.msg_count }}</td>
                            <td class="p-2 text-right">
                                <a href="/admin/deactivate_room/{{ room.code }}" 
                                   onclick="return confirm('DEACTIVATE ROOM {{ room.code }} PERMANENTLY?')"
                                   class="text-red-500 hover:text-red-400 uppercase tracking-widest">[ DEACTIVATE ]</a>
                            </td>
                        </tr>
                        {% endfor %}
                    </tbody>
                </table>
            </div>
            {% else %}
            <p class="text-gray-600 text-[12px] uppercase tracking-widest mb-8">No active private rooms.</p>
            {% endif %}
            
            <h2 class="text-xs text-white uppercase tracking-widest mb-4 border-b border-gray-800 pb-2">Active Users (last 2 mins)</h2>
            
            {% if users %}
            <div class="overflow-x-auto mb-4">
                <table class="w-full text-left text-xs">
                    <thead>
                        <tr class="text-gray-500 border-b border-gray-800 tracking-widest uppercase">
                            <th class="p-2 font-normal">Username</th>
                            <th class="p-2 font-normal">Last Seen</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for user in users %}
                        <tr class="border-b border-gray-800 hover:bg-gray-900 transition">
                            <td class="p-2 text-white">{{ user.username }}</td>
                            <td class="p-2 text-gray-500">{{ user.last_seen }}</td>
                        </tr>
                        {% endfor %}
                    </tbody>
                </table>
            </div>
            {% else %}
            <p class="text-gray-600 text-[12px] uppercase tracking-widest">No active users.</p>
            {% endif %}
        </div>
    </div>
    {% endif %}

</body>
</html>
"""

# --- Routes ---

@app.route('/')
def home():
    if 'username' in session and 'room_type' in session:
        return render_template_string(HTML_TEMPLATE)
    if 'username' in session:
        return render_template_string(HTML_TEMPLATE)
    return render_template_string(HTML_TEMPLATE)

@app.route('/login', methods=['POST'])
def login():
    cleanup_data() # Opportunistic cleanup
    username = request.form.get('username')
    if not username: return redirect(url_for('home'))

    # Check for unique username (if active in last 2 minutes)
    two_mins_ago = datetime.now(timezone.utc) - timedelta(minutes=2)
    exists = execute_query("SELECT 1 FROM active_users WHERE username = ? AND last_seen > ?", (username, two_mins_ago), fetch_one=True)
    
    if exists:
        flash("IDENTITY ALREADY ACTIVE. CHOOSE ANOTHER.")
        return redirect(url_for('home'))

    # Upsert new user
    update_user_presence(username)
    session.permanent = True
    session['username'] = username

    pending_code = session.pop('pending_room_code', None)
    if pending_code:
        room = execute_query('SELECT * FROM rooms WHERE code = ?', (pending_code,), fetch_one=True)
        if room:
            session['room_type'] = 'private'
            session['room_code'] = room['code']
            session['room_name'] = room['name']
        else:
            flash("INVALID FREQUENCY CODE")

    return redirect(url_for('home'))

@app.route('/logout')
def logout():
    # Remove from active users explicitly
    if 'username' in session:
        execute_query("DELETE FROM active_users WHERE username = ?", (session['username'],))
    session.clear()
    return redirect(url_for('home'))

@app.route('/join_global')
def join_global():
    session['room_type'] = 'global'
    session.pop('room_code', None)
    session.pop('room_name', None)
    return redirect(url_for('home'))

@app.route('/create_room', methods=['POST'])
def create_room():
    room_name = request.form.get('room_name')
    if not room_name: return redirect(url_for('home'))
        
    while True:
        code = ''.join(random.choices(string.ascii_uppercase, k=4))
        exists = execute_query('SELECT 1 FROM rooms WHERE code = ?', (code,), fetch_one=True)
        if not exists:
            execute_query('INSERT INTO rooms (code, name) VALUES (?, ?)', (code, room_name))
            break
    
    session['room_type'] = 'private'
    session['room_code'] = code
    session['room_name'] = room_name
    return redirect(url_for('home'))

@app.route('/join_room', methods=['POST'])
def join_room():
    code = request.form.get('room_code')
    if not code: return redirect(url_for('home'))
    code = code.upper()
    
    if not check_rate_limit(request.remote_addr, 'join_fail', 5, 60):
        flash("SECURITY LOCKOUT // TOO MANY FAILED ATTEMPTS")
        return redirect(url_for('home'))
    
    room = execute_query('SELECT * FROM rooms WHERE code = ?', (code,), fetch_one=True)
    
    if room:
        session['room_type'] = 'private'
        session['room_code'] = room['code']
        session['room_name'] = room['name']
    else:
        flash("INVALID FREQUENCY CODE")
    
    return redirect(url_for('home'))

@app.route('/join/<code>')
def join_room_link(code):
    code = code.upper()
    if not code.isalpha() or len(code) != 4:
        flash("INVALID FREQUENCY CODE")
        return redirect(url_for('home'))

    if 'username' not in session:
        session['pending_room_code'] = code
        return redirect(url_for('home'))

    if not check_rate_limit(request.remote_addr, 'join_fail', 5, 60):
        flash("SECURITY LOCKOUT // TOO MANY FAILED ATTEMPTS")
        return redirect(url_for('home'))

    room = execute_query('SELECT * FROM rooms WHERE code = ?', (code,), fetch_one=True)
    if room:
        session['room_type'] = 'private'
        session['room_code'] = room['code']
        session['room_name'] = room['name']
    else:
        flash("INVALID FREQUENCY CODE")

    return redirect(url_for('home'))

@app.route('/leave_room')
def leave_room():
    session.pop('room_type', None)
    session.pop('room_code', None)
    session.pop('room_name', None)
    return redirect(url_for('home'))

@app.route('/api/messages/<int:msg_id>', methods=['DELETE'])
def delete_message(msg_id):
    if 'username' not in session: return jsonify({"error": "Unauthorized"}), 401
    
    # Only allow deleting own messages
    execute_query("DELETE FROM messages WHERE id = ? AND username = ?", (msg_id, session['username']))
    return jsonify({"status": "deleted"})

@app.route('/api/messages', methods=['GET', 'POST'])
def api_messages():
    cleanup_data()
    if 'username' not in session: return jsonify({"error": "Unauthorized"}), 401
    
    room_code = session.get('room_code')
    update_user_presence(session['username'])
    
    if request.method == 'POST':
        if not check_rate_limit(request.remote_addr, 'send_msg', 5, 10):
            return jsonify({"error": "Rate limit exceeded"}), 429

        data = request.get_json(silent=True) or {}
        content = data.get('content')
        if isinstance(content, str) and 0 < len(content) <= 32768:
            execute_query(
                'INSERT INTO messages (username, content, room_code, timestamp) VALUES (?, ?, ?, ?)',
                (session['username'], content, room_code, datetime.now(timezone.utc))
            )
            return jsonify({"status": "sent"})
        return jsonify({"error": "Invalid message"}), 400

    # GET
    if room_code:
        messages = execute_query('SELECT * FROM messages WHERE room_code = ? ORDER BY timestamp ASC', (room_code,), fetch_all=True)
    else:
        messages = execute_query('SELECT * FROM messages WHERE room_code IS NULL ORDER BY timestamp ASC', fetch_all=True)
    
    # Convert datetime objects to string for JSON serialization
    for msg in messages:
        if isinstance(msg['timestamp'], datetime):
            msg['timestamp'] = msg['timestamp'].isoformat()

    return jsonify({
        "messages": messages,
        "active_count": get_active_user_count()
    })

@app.route('/admin')
def admin_dashboard():
    if not session.get('admin_logged_in'):
        return render_template_string(ADMIN_TEMPLATE)
    
    # Fetch stats
    stats = {}
    
    # Active users
    users = execute_query("SELECT * FROM active_users ORDER BY last_seen DESC", fetch_all=True)
    stats['user_count'] = len(users) if users else 0
    
    # Private Rooms
    rooms = execute_query('''
        SELECT r.code, r.name, r.created_at, COUNT(m.id) as msg_count 
        FROM rooms r 
        LEFT JOIN messages m ON r.code = m.room_code 
        GROUP BY r.code, r.name, r.created_at
        ORDER BY r.created_at DESC
    ''', fetch_all=True)
    stats['room_count'] = len(rooms) if rooms else 0
    
    # Total messages
    msg_res = execute_query("SELECT COUNT(*) as count FROM messages", fetch_one=True)
    if msg_res and 'count' in msg_res:
        stats['message_count'] = msg_res['count']
    else:
        stats['message_count'] = 0
        
    return render_template_string(ADMIN_TEMPLATE, stats=stats, rooms=rooms, users=users)

@app.route('/admin/login', methods=['POST'])
def admin_login():
    if not check_rate_limit(request.remote_addr, 'admin_login_fail', 5, 300):
        flash("SECURITY LOCKOUT // RATE LIMIT EXCEEDED")
        return redirect(url_for('admin_dashboard'))

    username = request.form.get('admin_username', '')
    password = request.form.get('admin_password', '')
    key = request.form.get('admin_key', '')
    
    if (check_password_hash(ADMIN_USER_HASH, username) and 
        check_password_hash(ADMIN_PASS_HASH, password) and 
        check_password_hash(ADMIN_KEY_HASH, key)):
        session.permanent = True
        session['admin_logged_in'] = True
        return redirect(url_for('admin_dashboard'))
    
    flash("ACCESS DENIED // INVALID CREDENTIALS")
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/deactivate_room/<code>')
def admin_deactivate_room(code):
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_dashboard'))
    
    execute_query("DELETE FROM messages WHERE room_code = ?", (code,))
    execute_query("DELETE FROM rooms WHERE code = ?", (code,))
    flash(f"ROOM {code} DEACTIVATED")
    return redirect(url_for('admin_dashboard'))

if __name__ == '__main__':
    app.run(debug=False, port=5000)
