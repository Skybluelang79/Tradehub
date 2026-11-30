import initSqlJs from 'sql.js';
import fs from 'fs';
import { join } from 'path';
import { __dirname } from './src/paths.js';
import logger from './src/logger.js';

// __dirname is server/src, so this resolves to server/tradehub.db -- the same
// file the Python backend uses. It previously pointed at server/src/tradehub.db,
// so running either backend silently wrote to a different database.
const DB_PATH = process.env.DB_PATH || join(__dirname, '..', 'tradehub.db');
const USE_BLOB = process.env.NETLIFY === 'true' || process.env.DB_BLOB === 'true' || !!process.env.AWS_LAMBDA_FUNCTION_NAME;

let SQL;
let sqlPromise = null;
const SQL_WASM_CANDIDATES = [
  join(__dirname, '..', '..', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(__dirname, '..', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(__dirname, 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(__dirname, '..', '..', '..', 'server', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(process.cwd(), 'server', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(process.cwd(), 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
  join(__dirname, 'sql-wasm.wasm'),
];
let wasmCache = null;
function findWasmIn(dir, depth) {
  if (depth > 4) return null;
  const probe = join(dir, 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm');
  try {
    if (fs.existsSync(probe)) return probe;
  } catch {}
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return null;
  }
  for (const entry of entries) {
    if (entry.isDirectory() && !entry.name.startsWith('.') && entry.name !== 'node_modules') {
      const hit = findWasmIn(join(dir, entry.name), depth + 1);
      if (hit) return hit;
    }
  }
  return null;
}
function locateSqlWasm() {
  if (wasmCache) return wasmCache;
  for (const candidate of SQL_WASM_CANDIDATES) {
    try {
      if (fs.existsSync(candidate)) {
        wasmCache = candidate;
        return candidate;
      }
    } catch {}
  }
  try {
    const found = findWasmIn(process.cwd(), 0);
    if (found) {
      const tmp =
        process.platform === 'win32'
          ? join(process.env.TEMP || process.cwd(), 'sql-wasm.wasm')
          : '/tmp/sql-wasm.wasm';
      fs.copyFileSync(found, tmp);
      wasmCache = tmp;
      return tmp;
    }
  } catch {}
  wasmCache = SQL_WASM_CANDIDATES[0];
  return wasmCache;
}
function getSql() {
  if (!sqlPromise) {
    sqlPromise = initSqlJs({
      locateFile: (file) => (file === 'sql-wasm.wasm' ? locateSqlWasm() : file),
    });
  }
  return sqlPromise;
}

let rawDb;
let initialized = false;
let initPromise = null;
let blobStore = null;

let dirty = false;
let flushing = false;
let pendingFlush = Promise.resolve();

function prepare(sql) {
  return {
    get(...params) {
      const stmt = rawDb.prepare(sql);
      if (params.length) stmt.bind(params.length === 1 && Array.isArray(params[0]) ? params[0] : params);
      let result = null;
      if (stmt.step()) result = stmt.getAsObject();
      stmt.free();
      return result;
    },
    all(...params) {
      const stmt = rawDb.prepare(sql);
      if (params.length) stmt.bind(params.length === 1 && Array.isArray(params[0]) ? params[0] : params);
      const results = [];
      while (stmt.step()) results.push(stmt.getAsObject());
      stmt.free();
      return results;
    },
    run(...params) {
      const flat = params.length === 1 && Array.isArray(params[0]) ? params[0] : params;
      rawDb.run(sql, flat);
      queueFlush();
      return { changes: rawDb.getRowsModified(), lastInsertRowid: rawDb.exec("SELECT last_insert_rowid() as id").pop()?.values[0]?.[0] || 0 };
    },
  };
}

function exec(sql) {
  rawDb.exec(sql);
  queueFlush();
}

function pragma(str) {
  try { rawDb.run(`PRAGMA ${str}`); } catch {}
}

function saveDBFile() {
  try {
    const data = rawDb.export();
    // Write to a sibling temp file and rename into place. The whole database
    // is rewritten on every statement, so a crash mid-write would otherwise
    // leave a truncated file and there is no journal left to recover from.
    const tmp = `${DB_PATH}.tmp`;
    fs.writeFileSync(tmp, Buffer.from(data));
    fs.renameSync(tmp, DB_PATH);
  } catch (err) {
    // Never swallow this: the failure is invisible until the next restart,
    // when every write since the last successful save reappears as missing data.
    logger.error('Failed to persist database to %s: %s', DB_PATH, err?.message || err);
  }
}

function transaction(callback) {
  return (...args) => {
    try {
      rawDb.run('BEGIN TRANSACTION');
      const result = callback(...args);
      rawDb.run('COMMIT');
      queueFlush();
      return result;
    } catch (err) {
      try { rawDb.run('ROLLBACK'); } catch {}
      queueFlush();
      throw err;
    }
  };
}

async function getBlobStore() {
  if (blobStore) return blobStore;
  const { getStore } = await import('@netlify/blobs');
  blobStore = getStore({ name: 'tradehub-db' });
  return blobStore;
}

async function persist() {
  const store = await getBlobStore();
  const data = rawDb.export();
  await store.set('tradehub.db', Buffer.from(data));
}

function queueFlush() {
  if (!initialized) return;
  if (!USE_BLOB) {
    saveDBFile();
    return;
  }
  dirty = true;
  if (!flushing) {
    flushing = true;
    pendingFlush = (async () => {
      do {
        dirty = false;
        try {
          await persist();
        } catch (err) {
          dirty = true;
          break;
        }
      } while (dirty);
    })().finally(() => {
      flushing = false;
    });
  }
}

const db = { prepare, exec, pragma, transaction };

function applySchema() {
  db.exec(`
    CREATE TABLE IF NOT EXISTS users (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      email TEXT UNIQUE NOT NULL,
      password TEXT NOT NULL,
      avatar TEXT DEFAULT '',
      bio TEXT DEFAULT '',
      phone TEXT DEFAULT '',
      location_lat REAL,
      location_lng REAL,
      location_address TEXT DEFAULT '',
      verified INTEGER DEFAULT 0,
      rating REAL DEFAULT 0,
      review_count INTEGER DEFAULT 0,
      two_factor_enabled INTEGER DEFAULT 0,
      two_factor_secret TEXT DEFAULT '',
      two_factor_backup_codes TEXT DEFAULT '[]',
      kyc_status TEXT DEFAULT 'none',
      kyc_submitted_at TEXT,
      kyc_verified_at TEXT,
      kyc_data TEXT DEFAULT '{}',
      store_slug TEXT UNIQUE,
      store_banner TEXT DEFAULT '',
      store_description TEXT DEFAULT '',
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS items (
      id TEXT PRIMARY KEY,
      title TEXT NOT NULL,
      description TEXT DEFAULT '',
      price REAL NOT NULL,
      sale_price REAL,
      sale_ends_at TEXT,
      category TEXT NOT NULL,
      condition TEXT DEFAULT 'good',
      status TEXT DEFAULT 'active',
      seller_id TEXT NOT NULL,
      location_lat REAL,
      location_lng REAL,
      location_address TEXT DEFAULT '',
      views INTEGER DEFAULT 0,
      favorites INTEGER DEFAULT 0,
      boosted INTEGER DEFAULT 0,
      boost_expires_at TEXT,
      quantity INTEGER DEFAULT 1,
      currency TEXT DEFAULT 'NGN',
      shipping_fee_cents INTEGER DEFAULT 0,
      free_shipping_threshold_cents INTEGER DEFAULT 0,
      pickup_available INTEGER DEFAULT 1,
      processing_days INTEGER DEFAULT 2,
      shipping_notes TEXT DEFAULT '',
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS bids (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      bidder_id TEXT NOT NULL,
      amount REAL NOT NULL,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS item_images (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      url TEXT NOT NULL,
      sort_order INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS conversations (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      buyer_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      last_message TEXT DEFAULT '',
      last_message_time TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS messages (
      id TEXT PRIMARY KEY,
      conversation_id TEXT NOT NULL,
      sender_id TEXT NOT NULL,
      text TEXT NOT NULL,
      encrypted INTEGER DEFAULT 0,
      ciphertext TEXT,
      iv TEXT,
      read INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS reviews (
      id TEXT PRIMARY KEY,
      reviewer_id TEXT NOT NULL,
      reviewee_id TEXT NOT NULL,
      item_id TEXT,
      rating INTEGER NOT NULL,
      text TEXT DEFAULT '',
      verified INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS favorites (
      user_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      price_at_add REAL,
      created_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (user_id, item_id)
    );

    CREATE TABLE IF NOT EXISTS payment_methods (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      paystack_authorization_code TEXT,
      brand TEXT NOT NULL,
      card_type TEXT DEFAULT '',
      last4 TEXT NOT NULL,
      exp_month INTEGER,
      exp_year INTEGER,
      is_default INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS transactions (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      item_title TEXT NOT NULL,
      item_image TEXT DEFAULT '',
      amount REAL NOT NULL,
      currency TEXT DEFAULT 'NGN',
      buyer_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      payment_method_id TEXT,
      status TEXT DEFAULT 'pending',
      paystack_reference TEXT,
      variant_option_id TEXT,
      variant_label TEXT DEFAULT '',
      quantity INTEGER DEFAULT 1,
      refunded_cents INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now')),
      completed_at TEXT
    );

    CREATE TABLE IF NOT EXISTS addresses (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      label TEXT DEFAULT 'Home',
      full_name TEXT NOT NULL,
      phone TEXT DEFAULT '',
      line1 TEXT NOT NULL,
      line2 TEXT DEFAULT '',
      city TEXT NOT NULL,
      region TEXT DEFAULT '',
      postal_code TEXT DEFAULT '',
      country TEXT NOT NULL DEFAULT 'NG',
      is_default INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS orders (
      id TEXT PRIMARY KEY,
      buyer_id TEXT NOT NULL,
      currency TEXT DEFAULT 'NGN',
      subtotal_cents INTEGER NOT NULL DEFAULT 0,
      shipping_cents INTEGER NOT NULL DEFAULT 0,
      tax_cents INTEGER NOT NULL DEFAULT 0,
      discount_cents INTEGER NOT NULL DEFAULT 0,
      total_cents INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'pending',
      shipping_address_id TEXT,
      billing_address_id TEXT,
      shipping_address_json TEXT DEFAULT '{}',
      billing_address_json TEXT DEFAULT '{}',
      payment_reference TEXT,
      payment_method TEXT DEFAULT '',
      fulfillment_method TEXT DEFAULT 'shipping',
      shipping_breakdown_json TEXT DEFAULT '[]',
      tax_breakdown_json TEXT DEFAULT '[]',
      tax_label TEXT DEFAULT '',
      tax_rate REAL DEFAULT 0,
      refunded_cents INTEGER DEFAULT 0,
      cancelled_at TEXT,
      invoice_number TEXT,
      invoice_issued_at TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS order_items (
      id TEXT PRIMARY KEY,
      order_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      quantity INTEGER NOT NULL DEFAULT 1,
      unit_price_cents INTEGER NOT NULL DEFAULT 0,
      currency TEXT DEFAULT 'NGN',
      item_title TEXT DEFAULT '',
      item_image TEXT DEFAULT '',
      variant_option_id TEXT DEFAULT '',
      variant_label TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      refunded_cents INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS shipments (
      id TEXT PRIMARY KEY,
      order_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      carrier TEXT NOT NULL,
      service TEXT DEFAULT '',
      tracking_number TEXT DEFAULT '',
      tracking_url TEXT DEFAULT '',
      label_url TEXT DEFAULT '',
      label_reference TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      shipped_at TEXT,
      delivered_at TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS returns (
      id TEXT PRIMARY KEY,
      order_id TEXT NOT NULL,
      order_item_id TEXT,
      buyer_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      reason TEXT NOT NULL,
      note TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'requested',
      rma_number TEXT,
      refund_txn_id TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      resolved_at TEXT
    );

    CREATE TABLE IF NOT EXISTS order_events (
      id TEXT PRIMARY KEY,
      order_id TEXT NOT NULL,
      type TEXT NOT NULL,
      actor_id TEXT,
      data TEXT DEFAULT '{}',
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS notifications (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      type TEXT NOT NULL,
      title TEXT NOT NULL,
      body TEXT DEFAULT '',
      read INTEGER DEFAULT 0,
      data TEXT DEFAULT '{}',
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS saved_searches (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      name TEXT NOT NULL,
      query TEXT DEFAULT '',
      category TEXT DEFAULT '',
      min_price REAL,
      max_price REAL,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS saved_search_alerts (
      search_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      user_id TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (search_id, item_id)
    );

    CREATE TABLE IF NOT EXISTS templates (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      name TEXT NOT NULL,
      title TEXT DEFAULT '',
      description TEXT DEFAULT '',
      price TEXT DEFAULT '',
      category TEXT DEFAULT '',
      condition TEXT DEFAULT '',
      quantity INTEGER DEFAULT 1,
      sale_price TEXT DEFAULT '',
      variants TEXT DEFAULT '[]',
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS reports (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      reporter_id TEXT NOT NULL,
      reason TEXT NOT NULL,
      description TEXT DEFAULT '',
      status TEXT DEFAULT 'pending',
      resolved_at TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS item_variants (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      name TEXT NOT NULL,
      variant_values TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS item_variant_options (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      variant_name TEXT NOT NULL,
      value TEXT NOT NULL,
      sku TEXT DEFAULT '',
      price_cents INTEGER,
      stock INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE INDEX IF NOT EXISTS idx_variant_options_item ON item_variant_options(item_id);

    CREATE TABLE IF NOT EXISTS email_verifications (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      token TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      used INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS password_resets (
      id TEXT PRIMARY KEY,
      email TEXT NOT NULL,
      token TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      used INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS refresh_tokens (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      token TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      revoked INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS disputes (
      id TEXT PRIMARY KEY,
      transaction_id TEXT NOT NULL,
      opened_by TEXT NOT NULL,
      reason TEXT NOT NULL,
      description TEXT DEFAULT '',
      status TEXT DEFAULT 'open',
      resolution TEXT DEFAULT '',
      resolved_by TEXT,
      resolved_at TEXT,
      evidence_deadline TEXT,
      auto_resolved_at TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS dispute_evidence (
      id TEXT PRIMARY KEY,
      dispute_id TEXT NOT NULL,
      user_id TEXT NOT NULL,
      type TEXT DEFAULT 'text',
      content TEXT DEFAULT '',
      url TEXT DEFAULT '',
      filename TEXT DEFAULT '',
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS blocked_users (
      blocker_id TEXT NOT NULL,
      blocked_id TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (blocker_id, blocked_id)
    );

    CREATE TABLE IF NOT EXISTS follows (
      follower_id TEXT NOT NULL,
      following_id TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (follower_id, following_id)
    );

    CREATE TABLE IF NOT EXISTS platform_settings (
      key TEXT PRIMARY KEY,
      value TEXT DEFAULT '',
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS promotions (
      id TEXT PRIMARY KEY,
      code TEXT UNIQUE NOT NULL,
      discount_type TEXT NOT NULL,
      discount_value REAL NOT NULL,
      max_uses INTEGER DEFAULT 0,
      used_count INTEGER DEFAULT 0,
      min_purchase REAL,
      expires_at TEXT,
      active INTEGER DEFAULT 1,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS audit_logs (
      id TEXT PRIMARY KEY,
      admin_id TEXT,
      action TEXT NOT NULL,
      entity_type TEXT,
      entity_id TEXT,
      details TEXT DEFAULT '{}',
      ip_address TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS user_reports (
      id TEXT PRIMARY KEY,
      reported_user_id TEXT NOT NULL,
      reporter_id TEXT NOT NULL,
      reason TEXT NOT NULL,
      description TEXT DEFAULT '',
      status TEXT DEFAULT 'pending',
      resolved_at TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS subscriptions (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL UNIQUE,
      plan TEXT NOT NULL DEFAULT 'free',
      status TEXT NOT NULL DEFAULT 'trial',
      stripe_subscription_id TEXT,
      current_period_start TEXT,
      current_period_end TEXT,
      trial_end TEXT,
      cancelled_at TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS user_settings (
      user_id TEXT PRIMARY KEY,
      notifications INTEGER DEFAULT 1,
      dark_mode INTEGER DEFAULT 0,
      location_enabled INTEGER DEFAULT 1,
      distance_unit TEXT DEFAULT 'km',
      language TEXT DEFAULT 'English',
      profile_visibility TEXT DEFAULT 'public',
      notif_push INTEGER DEFAULT 1,
      notif_saved_searches INTEGER DEFAULT 1,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS wallets (
      user_id TEXT PRIMARY KEY,
      credit_cents INTEGER NOT NULL DEFAULT 0,
      available_cents INTEGER NOT NULL DEFAULT 0,
      pending_cents INTEGER NOT NULL DEFAULT 0,
      lifetime_cents INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS gift_cards (
      id TEXT PRIMARY KEY,
      code TEXT NOT NULL UNIQUE,
      brand_id TEXT,
      card_type TEXT DEFAULT 'digital',
      original_cents INTEGER NOT NULL,
      purchase_cents INTEGER,
      balance_cents INTEGER NOT NULL,
      issued_by TEXT,
      note TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'active',
      redeemed_by TEXT,
      redeemed_at TEXT,
      expires_at TEXT,
      voided_at TEXT,
      voided_by TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS gift_card_brands (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      description TEXT DEFAULT '',
      category TEXT DEFAULT 'general',
      front_image TEXT DEFAULT '',
      back_image TEXT DEFAULT '',
      active INTEGER DEFAULT 1,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS gift_card_purchases (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      brand_id TEXT,
      amount_cents INTEGER NOT NULL,
      currency TEXT DEFAULT 'NGN',
      reference TEXT UNIQUE,
      status TEXT NOT NULL DEFAULT 'pending',
      payment_method TEXT DEFAULT 'card',
      card_id TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      completed_at TEXT
    );

    CREATE TABLE IF NOT EXISTS payouts (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      amount_cents INTEGER NOT NULL,
      fee_cents INTEGER NOT NULL DEFAULT 0,
      currency TEXT DEFAULT 'NGN',
      method TEXT NOT NULL,
      method_details TEXT DEFAULT '{}',
      status TEXT NOT NULL DEFAULT 'pending',
      provider_ref TEXT,
      recipient_code TEXT,
      transfer_code TEXT,
      admin_notes TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      processed_at TEXT
    );

    CREATE TABLE IF NOT EXISTS carts (
      user_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      variant_option_id TEXT,
      quantity INTEGER NOT NULL DEFAULT 1,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (user_id, item_id)
    );

    CREATE INDEX IF NOT EXISTS idx_carts_user ON carts(user_id);
    CREATE INDEX IF NOT EXISTS idx_transactions_created ON transactions(created_at);
    CREATE INDEX IF NOT EXISTS idx_transactions_status ON transactions(status);

    CREATE TABLE IF NOT EXISTS gift_card_designs (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      brand_id TEXT,
      image_url TEXT NOT NULL,
      note TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS offers (
      id TEXT PRIMARY KEY,
      item_id TEXT NOT NULL,
      buyer_id TEXT NOT NULL,
      seller_id TEXT NOT NULL,
      amount_cents INTEGER NOT NULL,
      currency TEXT DEFAULT 'NGN',
      message TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending',
      offered_by TEXT NOT NULL DEFAULT 'buyer',
      parent_offer_id TEXT,
      responder_note TEXT DEFAULT '',
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS verification_requests (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      id_type TEXT NOT NULL,
      id_number TEXT NOT NULL,
      id_image_url TEXT NOT NULL,
      selfie_url TEXT,
      status TEXT NOT NULL DEFAULT 'pending',
      admin_note TEXT DEFAULT '',
      admin_id TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      reviewed_at TEXT
    );

    CREATE TABLE IF NOT EXISTS referrals (
      id TEXT PRIMARY KEY,
      referrer_id TEXT NOT NULL,
      referred_id TEXT NOT NULL,
      code TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      reward_cents INTEGER NOT NULL DEFAULT 100000,
      created_at TEXT DEFAULT (datetime('now')),
      credited_at TEXT
    );

    CREATE TABLE IF NOT EXISTS message_attachments (
      id TEXT PRIMARY KEY,
      message_id TEXT NOT NULL,
      conversation_id TEXT NOT NULL,
      sender_id TEXT NOT NULL,
      kind TEXT NOT NULL DEFAULT 'image',
      url TEXT NOT NULL,
      filename TEXT DEFAULT '',
      mime TEXT DEFAULT '',
      size INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS conversation_settings (
      conversation_id TEXT NOT NULL,
      user_id TEXT NOT NULL,
      pinned INTEGER DEFAULT 0,
      muted INTEGER DEFAULT 0,
      updated_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (conversation_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS call_logs (
      id TEXT PRIMARY KEY,
      conversation_id TEXT NOT NULL,
      caller_id TEXT NOT NULL,
      callee_id TEXT NOT NULL,
      kind TEXT NOT NULL DEFAULT 'audio',
      status TEXT NOT NULL DEFAULT 'ringing',
      started_at TEXT DEFAULT (datetime('now')),
      answered_at TEXT,
      ended_at TEXT,
      duration_seconds INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS support_tickets (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      category TEXT NOT NULL,
      subject TEXT NOT NULL,
      message TEXT NOT NULL,
      contact_email TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'open',
      context TEXT DEFAULT 'general',
      handoff INTEGER DEFAULT 0,
      assigned_admin_id TEXT,
      last_message_at TEXT,
      created_at TEXT DEFAULT (datetime('now')),
      updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS support_messages (
      id TEXT PRIMARY KEY,
      thread_id TEXT NOT NULL,
      sender_id TEXT NOT NULL,
      sender_role TEXT NOT NULL DEFAULT 'user',
      text TEXT NOT NULL,
      read_at TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    );

    -- One-time codes for signing in with a phone number instead of an email.
    -- The code itself is never stored, only a peppered hash.
    CREATE TABLE IF NOT EXISTS phone_otp_codes (
      id TEXT PRIMARY KEY,
      phone TEXT NOT NULL,
      purpose TEXT NOT NULL DEFAULT 'login',
      code_hash TEXT NOT NULL,
      attempts INTEGER DEFAULT 0,
      consumed INTEGER DEFAULT 0,
      expires_at TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now'))
    );

    -- Passkeys (WebAuthn) registered against a user's fingerprint, face or
    -- device PIN. Public keys are stored base64-encoded.
    CREATE TABLE IF NOT EXISTS webauthn_credentials (
      id TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      credential_id TEXT UNIQUE NOT NULL,
      public_key TEXT NOT NULL,
      counter INTEGER DEFAULT 0,
      transports TEXT DEFAULT '',
      device_label TEXT DEFAULT '',
      backed_up INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now')),
      last_used_at TEXT
    );

    -- Short-lived WebAuthn challenges, so a response can only be verified
    -- against the exact challenge that was issued for it.
    CREATE TABLE IF NOT EXISTS webauthn_challenges (
      id TEXT PRIMARY KEY,
      challenge TEXT UNIQUE NOT NULL,
      user_id TEXT,
      purpose TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now'))
    );

    CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets(user_id);
    CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets(status);
    CREATE INDEX IF NOT EXISTS idx_support_messages_thread ON support_messages(thread_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_phone_otp_phone ON phone_otp_codes(phone);
    CREATE INDEX IF NOT EXISTS idx_webauthn_credentials_user ON webauthn_credentials(user_id);
    CREATE INDEX IF NOT EXISTS idx_webauthn_challenges_expiry ON webauthn_challenges(expires_at);

  `);

  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
    CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);
    CREATE INDEX IF NOT EXISTS idx_items_seller ON items(seller_id);
    CREATE INDEX IF NOT EXISTS idx_items_created ON items(created_at);
    CREATE INDEX IF NOT EXISTS idx_items_price ON items(price);
    CREATE INDEX IF NOT EXISTS idx_saved_searches_user ON saved_searches(user_id);
    CREATE INDEX IF NOT EXISTS idx_offers_item ON offers(item_id);
    CREATE INDEX IF NOT EXISTS idx_offers_buyer ON offers(buyer_id);
    CREATE INDEX IF NOT EXISTS idx_offers_seller ON offers(seller_id);
    CREATE INDEX IF NOT EXISTS idx_verifications_user ON verification_requests(user_id);
    CREATE INDEX IF NOT EXISTS idx_verifications_status ON verification_requests(status);
    CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_id);
    CREATE INDEX IF NOT EXISTS idx_referrals_referred ON referrals(referred_id);
    CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_attachments_message ON message_attachments(message_id);
    CREATE INDEX IF NOT EXISTS idx_attachments_conversation ON message_attachments(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_calls_conversation ON call_logs(conversation_id);
  `);

  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_addresses_user ON addresses(user_id);
    CREATE INDEX IF NOT EXISTS idx_orders_buyer ON orders(buyer_id);
    CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
    CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at);
    CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
    CREATE INDEX IF NOT EXISTS idx_order_items_seller ON order_items(seller_id);
    CREATE INDEX IF NOT EXISTS idx_shipments_order ON shipments(order_id);
    CREATE INDEX IF NOT EXISTS idx_shipments_tracking ON shipments(tracking_number);
    CREATE INDEX IF NOT EXISTS idx_returns_order ON returns(order_id);
    CREATE INDEX IF NOT EXISTS idx_returns_buyer ON returns(buyer_id);
    CREATE INDEX IF NOT EXISTS idx_returns_seller ON returns(seller_id);
    CREATE INDEX IF NOT EXISTS idx_returns_status ON returns(status);
    CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id);
  `);

  // Lookup paths that previously had no index and scanned the whole table.
  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_notifications_user_created ON notifications(user_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_conversations_buyer ON conversations(buyer_id);
    CREATE INDEX IF NOT EXISTS idx_conversations_seller ON conversations(seller_id);
    CREATE INDEX IF NOT EXISTS idx_transactions_buyer ON transactions(buyer_id);
    CREATE INDEX IF NOT EXISTS idx_transactions_seller ON transactions(seller_id);
    CREATE INDEX IF NOT EXISTS idx_transactions_status ON transactions(status);
    CREATE INDEX IF NOT EXISTS idx_reviews_reviewee ON reviews(reviewee_id);
    CREATE INDEX IF NOT EXISTS idx_reviews_reviewer ON reviews(reviewer_id);
    CREATE INDEX IF NOT EXISTS idx_reports_item ON reports(item_id);
    CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
    CREATE INDEX IF NOT EXISTS idx_favorites_item ON favorites(item_id);
    CREATE INDEX IF NOT EXISTS idx_disputes_transaction ON disputes(transaction_id);
    CREATE INDEX IF NOT EXISTS idx_disputes_status ON disputes(status);
    CREATE INDEX IF NOT EXISTS idx_dispute_evidence_dispute ON dispute_evidence(dispute_id);
    CREATE INDEX IF NOT EXISTS idx_audit_logs_admin ON audit_logs(admin_id);
    CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at);
    CREATE INDEX IF NOT EXISTS idx_follows_following ON follows(following_id);
  `);

  migrate();
}

function ensureColumn(table, column, definition) {
  const cols = db.prepare(`PRAGMA table_info(${table})`).all();
  if (!cols.some((c) => c.name === column)) {
    db.exec(`ALTER TABLE ${table} ADD COLUMN ${column} ${definition}`);
  }
}

function migrate() {
  ensureColumn('user_settings', 'notif_messages', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'notif_price_drops', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'notif_followers', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'notif_boosts', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'notif_saved_searches', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'notif_push', 'INTEGER DEFAULT 1');
  ensureColumn('user_settings', 'currency', "TEXT DEFAULT 'NGN'");
  ensureColumn('users', 'avatar', "TEXT DEFAULT ''");
  ensureColumn('users', 'bio', "TEXT DEFAULT ''");
  ensureColumn('users', 'phone', "TEXT DEFAULT ''");
  ensureColumn('users', 'location_lat', 'REAL');
  ensureColumn('users', 'location_lng', 'REAL');
  ensureColumn('users', 'location_address', "TEXT DEFAULT ''");
  ensureColumn('users', 'is_admin', 'INTEGER DEFAULT 0');
  ensureColumn('transactions', 'order_id', 'TEXT');
  ensureColumn('transactions', 'method', "TEXT DEFAULT 'card'");
  ensureColumn('transactions', 'provider_ref', "TEXT DEFAULT ''");
  ensureColumn('transactions', 'fee_amount', 'REAL DEFAULT 0');
  ensureColumn('transactions', 'net_amount', 'REAL DEFAULT 0');
  ensureColumn('gift_cards', 'brand_id', 'TEXT');
  ensureColumn('gift_cards', 'card_type', "TEXT DEFAULT 'digital'");
  ensureColumn('gift_cards', 'purchase_cents', 'INTEGER');
  ensureColumn('gift_cards', 'voided_at', 'TEXT');
  ensureColumn('gift_cards', 'voided_by', 'TEXT');
  ensureColumn('gift_cards', 'sold_to', 'TEXT');
  ensureColumn('gift_cards', 'sold_at', 'TEXT');
  ensureColumn('gift_cards', 'payment_reference', 'TEXT');
  ensureColumn('gift_cards', 'updated_at', 'TEXT');
  ensureColumn('gift_card_brands', 'sellable', 'INTEGER DEFAULT 0');
  ensureColumn('users', 'status', "TEXT DEFAULT 'active'");
  ensureColumn('users', 'username', "TEXT DEFAULT ''");
  ensureColumn('users', 'banned_reason', "TEXT DEFAULT ''");
  ensureColumn('transactions', 'promo_code', "TEXT DEFAULT ''");
  ensureColumn('transactions', 'discount_amount', 'REAL DEFAULT 0');
  ensureColumn('transactions', 'original_amount', 'REAL DEFAULT 0');
  ensureColumn('transactions', 'credit_cents', 'INTEGER DEFAULT 0');
  ensureColumn('transactions', 'currency', "TEXT DEFAULT 'NGN'");
  ensureColumn('transactions', 'paystack_reference', 'TEXT');
  ensureColumn('transactions', 'transaction_reference', 'TEXT');
  ensureColumn('transactions', 'bank_account_number', 'TEXT');
  ensureColumn('transactions', 'bank_account_name', 'TEXT');
  ensureColumn('transactions', 'bank_name', 'TEXT');
  ensureColumn('transactions', 'bank_expires_at', 'TEXT');

  ensureColumn('payment_methods', 'paystack_authorization_code', 'TEXT');
  ensureColumn('payment_methods', 'card_type', "TEXT DEFAULT ''");

  ensureColumn('payouts', 'currency', "TEXT DEFAULT 'NGN'");
  ensureColumn('payouts', 'recipient_code', 'TEXT');
  ensureColumn('payouts', 'transfer_code', 'TEXT');
  ensureColumn('favorites', 'price_at_add', 'REAL');
  ensureColumn('items', 'is_auction', 'INTEGER DEFAULT 0');
  ensureColumn('items', 'starting_bid', 'REAL');
  ensureColumn('items', 'min_increment', 'REAL DEFAULT 1');
  ensureColumn('items', 'auction_ends_at', 'TEXT');
  ensureColumn('items', 'auction_status', "TEXT DEFAULT 'pending'");
  ensureColumn('items', 'current_bid', 'REAL');
  ensureColumn('items', 'current_bidder_id', 'TEXT');
  ensureColumn('items', 'currency', "TEXT DEFAULT 'NGN'");
  ensureColumn('items', 'video_url', 'TEXT');
  ensureColumn('items', 'expires_at', 'TEXT');
  ensureColumn('items', 'expiry_warned_at', 'TEXT');
  ensureColumn('items', 'is_distress', 'INTEGER DEFAULT 0');
ensureColumn('items', 'locked_at', 'TEXT');
ensureColumn('items', 'lock_reason', 'TEXT');
ensureColumn('items', 'shipping_fee_cents', 'INTEGER DEFAULT 0');
ensureColumn('items', 'free_shipping_threshold_cents', 'INTEGER DEFAULT 0');
ensureColumn('items', 'pickup_available', 'INTEGER DEFAULT 1');
ensureColumn('items', 'processing_days', 'INTEGER DEFAULT 2');
ensureColumn('items', 'shipping_notes', "TEXT DEFAULT ''");

ensureColumn('orders', 'shipping_address_json', "TEXT DEFAULT '{}'");
ensureColumn('orders', 'billing_address_json', "TEXT DEFAULT '{}'");
ensureColumn('orders', 'payment_method', "TEXT DEFAULT ''");
ensureColumn('orders', 'fulfillment_method', "TEXT DEFAULT 'shipping'");
ensureColumn('orders', 'shipping_breakdown_json', "TEXT DEFAULT '[]'");
ensureColumn('orders', 'tax_breakdown_json', "TEXT DEFAULT '[]'");
ensureColumn('orders', 'tax_label', "TEXT DEFAULT ''");
ensureColumn('orders', 'tax_rate', 'REAL DEFAULT 0');
ensureColumn('orders', 'refunded_cents', 'INTEGER DEFAULT 0');
ensureColumn('orders', 'cancelled_at', 'TEXT');
ensureColumn('orders', 'invoice_number', 'TEXT');
ensureColumn('orders', 'invoice_issued_at', 'TEXT');

ensureColumn('order_items', 'item_title', "TEXT DEFAULT ''");
ensureColumn('order_items', 'item_image', "TEXT DEFAULT ''");
ensureColumn('order_items', 'variant_option_id', "TEXT DEFAULT ''");
ensureColumn('order_items', 'variant_label', "TEXT DEFAULT ''");
ensureColumn('order_items', 'refunded_cents', 'INTEGER DEFAULT 0');

ensureColumn('shipments', 'label_url', "TEXT DEFAULT ''");
ensureColumn('shipments', 'label_reference', "TEXT DEFAULT ''");
ensureColumn('shipments', 'updated_at', 'TEXT');

ensureColumn('transactions', 'variant_option_id', 'TEXT');
ensureColumn('transactions', 'variant_label', "TEXT DEFAULT ''");
ensureColumn('transactions', 'quantity', 'INTEGER DEFAULT 1');
ensureColumn('transactions', 'refunded_cents', 'INTEGER DEFAULT 0');

ensureColumn('carts', 'variant_option_id', 'TEXT');

  ensureColumn('users', 'firebase_uid', "TEXT DEFAULT ''");
  ensureColumn('users', 'auth_provider', "TEXT DEFAULT 'local'");
  ensureColumn('users', 'paystack_customer_code', "TEXT DEFAULT ''");
  ensureColumn('subscriptions', 'paystack_reference', 'TEXT');
  ensureColumn('subscriptions', 'pending_plan', 'TEXT');
  ensureColumn('subscriptions', 'paystack_subscription_code', 'TEXT');
  ensureColumn('subscriptions', 'paystack_email_token', 'TEXT');
  ensureColumn('user_settings', 'fcm_token', "TEXT DEFAULT ''");
ensureColumn('items', 'sold_to', 'TEXT');
ensureColumn('users', 'identity_verified', 'INTEGER DEFAULT 0');
ensureColumn('users', 'two_factor_enabled', 'INTEGER DEFAULT 0');
ensureColumn('users', 'two_factor_secret', "TEXT DEFAULT ''");
ensureColumn('users', 'two_factor_backup_codes', "TEXT DEFAULT '[]'");
ensureColumn('users', 'kyc_status', "TEXT DEFAULT 'none'");
ensureColumn('users', 'kyc_submitted_at', 'TEXT');
ensureColumn('users', 'kyc_verified_at', 'TEXT');
ensureColumn('users', 'kyc_data', "TEXT DEFAULT '{}'");
ensureColumn('users', 'store_slug', 'TEXT');
ensureColumn('users', 'store_banner', "TEXT DEFAULT ''");
ensureColumn('users', 'store_description', "TEXT DEFAULT ''");
ensureColumn('disputes', 'evidence_deadline', 'TEXT');
ensureColumn('disputes', 'auto_resolved_at', 'TEXT');
ensureColumn('users', 'referral_code', "TEXT DEFAULT ''");
ensureColumn('users', 'public_key', "TEXT DEFAULT ''");
ensureColumn('messages', 'type', "TEXT DEFAULT 'text'");
ensureColumn('messages', 'delivered', 'INTEGER DEFAULT 0');
ensureColumn('messages', 'reply_to_id', 'TEXT');
ensureColumn('messages', 'deleted_for_sender', 'INTEGER DEFAULT 0');
  ensureColumn('conversations', 'is_secure', 'INTEGER DEFAULT 0');
  ensureColumn('users', 'phone_verified', 'INTEGER DEFAULT 0');
  ensureColumn('promotions', 'updated_at', 'TEXT');

  ensureColumn('support_tickets', 'context', "TEXT DEFAULT 'general'");
  ensureColumn('support_tickets', 'handoff', 'INTEGER DEFAULT 0');
  ensureColumn('support_tickets', 'assigned_admin_id', 'TEXT');
  ensureColumn('support_tickets', 'last_message_at', 'TEXT');

  db.exec(`
    UPDATE user_settings SET currency = 'NGN' WHERE currency IS NULL OR currency = '' OR currency = 'USD';
    UPDATE offers SET currency = 'NGN' WHERE currency IS NULL OR currency = '' OR currency = 'USD';
    UPDATE platform_settings SET value = 'NGN' WHERE key = 'currency' AND (value IS NULL OR value = '' OR value = 'USD');
  `);

  db.exec(`
    UPDATE users SET kyc_status = 'verified', kyc_verified_at = COALESCE(kyc_verified_at, datetime('now'))
    WHERE identity_verified = 1 AND (kyc_status IS NULL OR kyc_status = 'none');
  `);

  ensureUniquePhoneIndex();
  ensureUniqueStoreSlugIndex();
  seedPlatformSettings();
}

function ensureUniqueStoreSlugIndex() {
  const clashes = db.prepare(`
    SELECT store_slug FROM users
    WHERE store_slug IS NOT NULL AND store_slug != ''
    GROUP BY store_slug HAVING COUNT(*) > 1
  `).all();

  for (const { store_slug: slug } of clashes) {
    db.prepare(`
      UPDATE users SET store_slug = NULL WHERE store_slug = ? AND id NOT IN (
        SELECT id FROM users WHERE store_slug = ? ORDER BY created_at ASC, id ASC LIMIT 1
      )
    `).run(slug, slug);
  }

  db.exec(`
    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_store_slug_unique
    ON users(store_slug) WHERE store_slug IS NOT NULL AND store_slug != '';
  `);
}

// Phone sign-in looks a user up by number, so two accounts must never share
// one. The index is created best-effort: an older database may already hold
// duplicates from before phone was an identifier, and failing to start would
// take the whole app down rather than just the feature. Blank numbers are
// excluded because every account has one by default.
function ensureUniquePhoneIndex() {
  const clashes = db.prepare(`
    SELECT phone FROM users
    WHERE phone IS NOT NULL AND phone != ''
    GROUP BY phone HAVING COUNT(*) > 1
  `).all();

  for (const { phone } of clashes) {
    console.warn(
      `Duplicate phone ${phone}: keeping the oldest account, clearing the rest so phone sign-in stays unambiguous`
    );
    db.prepare(`
      UPDATE users SET phone = '', phone_verified = 0 WHERE phone = ? AND id NOT IN (
        SELECT id FROM users WHERE phone = ? ORDER BY created_at ASC, id ASC LIMIT 1
      )
    `).run(phone, phone);
  }

  db.exec(`
    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone_unique
    ON users(phone) WHERE phone IS NOT NULL AND phone != '';
  `);
}

function seedPlatformSettings() {
  const defaults = {
    site_name: 'TradeHub',
    support_email: 'support@tradehub.app',
    maintenance_mode: '0',
    platform_fee_percent: '10',
    currency: 'NGN',
    tax_percent: '0',
    tax_label: 'VAT',
    tax_inclusive: '0',
    terms_url: '',
    privacy_url: '',
    about_text: '',
    ai_enabled: '1',
    ai_provider: 'openai',
    ai_model: 'gpt-4o-mini',
    ai_base_url: '',
    ai_api_key: '',
    ai_prompt_listing: '',
    ai_prompt_search: '',
    ai_prompt_question: '',
  };
  for (const [key, value] of Object.entries(defaults)) {
    db.prepare('INSERT OR IGNORE INTO platform_settings (key, value) VALUES (?, ?)').run(key, value);
  }
}

// These used to run before rawDb was assigned, so rawDb.run threw a TypeError
// that the helper below swallowed and neither pragma ever applied. WAL is
// meaningless for sql.js (the database is an in-memory buffer that is exported
// wholesale), so only foreign_keys is kept -- note the schema currently
// declares no REFERENCES clauses, so this is forward-looking rather than
// fixing existing integrity.
function applyConnectionPragmas() {
  try {
    rawDb.run('PRAGMA foreign_keys = ON');
  } catch (err) {
    logger.warn('Could not enable foreign_keys pragma: %s', err?.message || err);
  }
}

export function ensureLoaded() {
  if (initialized) return Promise.resolve();
  if (initPromise) return initPromise;

  initPromise = (async () => {
    SQL = await getSql();

    if (!USE_BLOB) {
      rawDb = fs.existsSync(DB_PATH) ? new SQL.Database(fs.readFileSync(DB_PATH)) : new SQL.Database();
      applyConnectionPragmas();
      applySchema();
      initialized = true;
      return;
    }

    let hasData = false;
    try {
      const store = await getBlobStore();
      const data = await store.get('tradehub.db', { type: 'arrayBuffer' });
      if (data && data.byteLength > 0) {
        try { rawDb?.close(); } catch {}
        rawDb = new SQL.Database(new Uint8Array(data));
        hasData = true;
      }
    } catch (err) {
      console.error('Failed to load DB from blob store:', err.message);
    }

    if (!hasData && fs.existsSync(DB_PATH)) {
      rawDb = new SQL.Database(fs.readFileSync(DB_PATH));
      hasData = true;
    }

    if (!rawDb) rawDb = new SQL.Database();

    applyConnectionPragmas();
    applySchema();
    initialized = true;

    if (!hasData) {
      dirty = true;
      try {
        await persist();
        dirty = false;
      } catch (err) {
        console.error('Failed to persist initial DB:', err.message);
      }
    }
  })();

  return initPromise;
}

export async function flushDB() {
  await ensureLoaded();
  if (!USE_BLOB) return;
  if (flushing) {
    await pendingFlush;
  } else if (dirty) {
    dirty = false;
    try {
      await persist();
    } catch (err) {
      dirty = true;
    }
  }
}

export async function exportDatabase() {
  await ensureLoaded();
  return Buffer.from(rawDb.export());
}

export async function replaceDatabase(buffer) {
  await ensureLoaded();
  if (!buffer || buffer.length < 1000) throw new Error('Invalid database payload');
  if (buffer.subarray(0, 16).toString('latin1') !== 'SQLite format 3\u0000') {
    throw new Error('The uploaded file is not a SQLite database');
  }

  const next = new SQL.Database(new Uint8Array(buffer));
  try {
    const check = next.exec('PRAGMA integrity_check');
    const verdict = check?.[0]?.values?.[0]?.[0];
    if (verdict !== 'ok') throw new Error('Database integrity check failed');
  } catch (err) {
    try { next.close(); } catch {}
    throw err;
  }

  const previous = rawDb;
  rawDb = next;
  try {
    applyConnectionPragmas();
    applySchema();
    initialized = true;
    queueFlush();
  } catch (err) {
    try { rawDb.close(); } catch {}
    rawDb = previous;
    initialized = true;
    throw new Error(`Restore failed: ${err.message}`);
  }
  try { previous.close(); } catch {}
  return { size: buffer.length };
}

export default db;
