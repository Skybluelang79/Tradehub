import { Router } from 'express';
import { v4 as uuidv4 } from 'uuid';
import db from '../db.js';
import { authenticateToken } from '../middleware/auth.js';
import { adminAuth } from '../middleware/adminAuth.js';
import { writeLimiter } from '../src/rateLimiter.js';
import { AppError } from '../src/errorHandler.js';
import { notify } from '../src/notifications.js';

const router = Router();
const adminRouter = Router();

const CATEGORIES = new Set(['payment', 'order', 'listing', 'account', 'safety', 'technical', 'other']);
const CONTEXTS = new Set(['general', 'payments', 'orders', 'listing', 'account']);
const BOT_ID = 'support-bot';
const BOT_NAME = 'TradeHub Bot';

const FAQS = [
  {
    id: 'escrow',
    category: 'payment',
    question: 'How does escrow protect my payment?',
    answer: 'Your payment is held by TradeHub until you confirm that you received the item as described. Only then is the money released to the seller. If something is wrong, open a dispute from Payments before confirming delivery.',
    keywords: ['escrow', 'hold', 'held', 'safe', 'secure', 'protection', 'buyer protection'],
  },
  {
    id: 'release',
    category: 'order',
    question: 'How do I release payment to the seller?',
    answer: 'Open Payments, find the transaction in Transaction History, then tap Confirm Delivery. Funds are also released automatically after the escrow window if you do not report a problem.',
    keywords: ['release', 'confirm', 'delivery', 'received', 'confirm delivery', 'auto release'],
  },
  {
    id: 'payout',
    category: 'payment',
    question: 'When will I receive my payout?',
    answer: 'Payouts are reviewed before they are sent to your bank. You can track each request under Payments → Payouts. Identity verification and two-factor authentication may be required before the first payout.',
    keywords: ['payout', 'withdraw', 'withdrawal', 'bank', 'money', 'earnings', 'cash out'],
  },
  {
    id: 'wallet',
    category: 'payment',
    question: 'What is store credit and how do I add it?',
    answer: 'Store credit comes from redeemed gift cards or approved refunds. Redeem a code from Payments → Gift Cards & Store Credit, then choose Store Credit at checkout. Credit is applied before any card payment.',
    keywords: ['credit', 'wallet', 'gift card', 'redeem', 'balance', 'voucher'],
  },
  {
    id: 'refund',
    category: 'payment',
    question: 'How do I request a refund?',
    answer: 'Open the transaction in Payments and use Refund if it is still in escrow. For completed orders, open a dispute or a return request so our team can review the case before funds move.',
    keywords: ['refund', 'money back', 'cancel', 'return', 'chargeback'],
  },
  {
    id: 'dispute',
    category: 'safety',
    question: 'What should I do if the item is not as described?',
    answer: 'Do not confirm delivery. Open a dispute from the transaction in Payments and add photos or messages as evidence. Funds stay in escrow while our team reviews the case.',
    keywords: ['dispute', 'not as described', 'wrong item', 'damaged', 'scam', 'fake', 'problem'],
  },
  {
    id: 'meetup',
    category: 'order',
    question: 'How do I arrange a meetup?',
    answer: 'Open the order in Payments and propose a date, time and meeting place under Meetup & Handoff. The other party can accept or decline, and you should confirm delivery only after the handoff is complete.',
    keywords: ['meetup', 'meeting', 'handoff', 'pickup', 'location', 'where'],
  },
  {
    id: 'card',
    category: 'technical',
    question: "Why can't I add or use my card?",
    answer: "Cards are verified through Paystack's secure popup. Check that card verification was completed, that you are online, and that the card supports online payments. You can also pay by bank transfer or store credit.",
    keywords: ['card', 'paystack', 'payment failed', 'declined', 'add card', 'bank transfer'],
  },
];

function faqAnswer(text) {
  const normalized = String(text || '').toLowerCase();
  let best = null;
  for (const faq of FAQS) {
    const score = faq.keywords.reduce((total, keyword) => total + (normalized.includes(keyword) ? 1 : 0), 0);
    if (score && (!best || score > best.score)) best = { score, faq };
  }
  return best?.faq || null;
}

function threadView(row, viewer = 'user') {
  const thread = { ...row };
  const last = db.prepare(
    'SELECT text, sender_role, created_at FROM support_messages WHERE thread_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1'
  ).get(thread.id);
  const unread = db.prepare(
    'SELECT COUNT(*) as count FROM support_messages WHERE thread_id = ? AND read_at IS NULL AND sender_role != ?'
  ).get(thread.id, viewer === 'user' ? 'user' : 'admin');
  thread.last_message = last?.text || thread.message || '';
  thread.last_message_role = last?.sender_role || 'user';
  thread.last_message_at = last?.created_at || thread.last_message_at || null;
  thread.unread_count = unread?.count || 0;
  thread.handoff = !!thread.handoff;
  return thread;
}

function messageView(row) {
  const message = { ...row };
  message.is_bot = message.sender_role === 'bot';
  if (message.sender_role === 'bot') message.sender_name = BOT_NAME;
  if (!message.sender_name) {
    message.sender_name = message.sender_role === 'admin' ? 'TradeHub Support' : 'You';
  }
  return message;
}

function getThread(threadId) {
  const thread = db.prepare(
    'SELECT t.*, u.name as user_name, u.avatar as user_avatar FROM support_tickets t JOIN users u ON u.id = t.user_id WHERE t.id = ?'
  ).get(threadId);
  if (!thread) throw new AppError(404, 'Conversation not found');
  return thread;
}

function getOwnedThread(threadId, user) {
  const thread = getThread(threadId);
  if (thread.user_id !== user.id && !user.isAdmin) throw new AppError(403, 'Not authorized');
  return thread;
}

function messagesFor(threadId) {
  const rows = db.prepare(
    'SELECT m.*, u.name as sender_name, u.avatar as sender_avatar FROM support_messages m LEFT JOIN users u ON u.id = m.sender_id WHERE m.thread_id = ? ORDER BY m.created_at ASC, m.rowid ASC'
  ).all(threadId);
  return rows.map(messageView);
}

function insertMessage(threadId, senderId, role, text) {
  const id = uuidv4();
  db.prepare(
    'INSERT INTO support_messages (id, thread_id, sender_id, sender_role, text) VALUES (?, ?, ?, ?, ?)'
  ).run(id, threadId, senderId, role, text);
  db.prepare(
    "UPDATE support_tickets SET last_message_at = datetime('now'), updated_at = datetime('now') WHERE id = ?"
  ).run(threadId);
  const row = db.prepare(
    'SELECT m.*, u.name as sender_name, u.avatar as sender_avatar FROM support_messages m LEFT JOIN users u ON u.id = m.sender_id WHERE m.id = ?'
  ).get(id);
  return messageView(row);
}

function hasAdminReply(threadId) {
  return !!db.prepare("SELECT 1 FROM support_messages WHERE thread_id = ? AND sender_role = 'admin' LIMIT 1").get(threadId);
}

function autoReply(thread, text, isFirst) {
  if (thread.handoff || hasAdminReply(thread.id)) return null;
  const match = faqAnswer(text);
  let reply;
  if (match) {
    reply = `${match.answer}\n\nIf that does not solve it, reply and a support agent will take over.`;
  } else if (isFirst) {
    const topics = FAQS.slice(0, 3).map((faq) => faq.question).join(', ');
    reply = `Hi! I'm TradeHub Bot. A support agent has been notified and will join this conversation shortly. Common questions include: ${topics}.`;
  } else {
    return null;
  }
  return insertMessage(thread.id, BOT_ID, 'bot', reply);
}

function notifyAdmins(thread, text) {
  const admins = db.prepare('SELECT id FROM users WHERE is_admin = 1').all();
  for (const admin of admins) {
    notify(
      admin.id,
      'support',
      'New support message',
      `${thread.user_name || 'A user'}: ${String(text).slice(0, 120)}`,
      { threadId: thread.id }
    );
  }
}

function broadcast(req, threadId, message) {
  req.app.locals.io?.to(`support:${threadId}`).emit('support_message', { threadId, message });
}

function readText(value, limit = 2000) {
  return String(value || '').trim().slice(0, limit + 1);
}

router.get('/faq', (req, res) => {
  res.json({
    faqs: FAQS.map(({ id, category, question, answer }) => ({ id, category, question, answer })),
  });
});

router.post('/conversations', authenticateToken, writeLimiter, (req, res) => {
  const body = req.body || {};
  const category = String(body.category || 'payment').trim();
  if (!CATEGORIES.has(category)) throw new AppError(400, 'Choose a valid category');
  const context = String(body.context || 'general').trim();
  const resolvedContext = CONTEXTS.has(context) ? context : 'general';
  const message = readText(body.message);
  if (!message) throw new AppError(400, 'Message is required');
  if (message.length > 2000) throw new AppError(400, 'Message must be 2000 characters or fewer');
  const subject = String(body.subject || '').trim() || `Support request · ${resolvedContext}`;
  if (subject.length > 200) throw new AppError(400, 'Subject must be 200 characters or fewer');

  const threadId = uuidv4();
  const handoff = body.human ? 1 : 0;
  db.prepare(
    'INSERT INTO support_tickets (id, user_id, category, subject, message, contact_email, status, context, handoff, last_message_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime(\'now\'))'
  ).run(threadId, req.user.id, category, subject, message, req.user.email || '', 'open', resolvedContext, handoff);
  const first = insertMessage(threadId, req.user.id, 'user', message);
  const thread = getThread(threadId);
  notifyAdmins(thread, message);
  const auto = handoff ? null : autoReply(thread, message, true);
  broadcast(req, threadId, first);
  if (auto) broadcast(req, threadId, auto);
  res.status(201).json({
    conversation: threadView(getThread(threadId)),
    messages: auto ? [first, auto] : [first],
  });
});

router.get('/conversations', authenticateToken, (req, res) => {
  const rows = db.prepare(
    'SELECT t.*, u.name as user_name, u.avatar as user_avatar FROM support_tickets t JOIN users u ON u.id = t.user_id WHERE t.user_id = ? ORDER BY COALESCE(t.last_message_at, t.created_at) DESC LIMIT 50'
  ).all(req.user.id);
  res.json({ conversations: rows.map((row) => threadView(row)) });
});

router.get('/unread/count', authenticateToken, (req, res) => {
  const row = db.prepare(
    "SELECT COUNT(*) as count FROM support_messages m JOIN support_tickets t ON t.id = m.thread_id WHERE t.user_id = ? AND m.read_at IS NULL AND m.sender_role != 'user'"
  ).get(req.user.id);
  res.json({ count: row?.count || 0 });
});

router.get('/conversations/:threadId/messages', authenticateToken, (req, res) => {
  getOwnedThread(req.params.threadId, req.user);
  db.prepare(
    "UPDATE support_messages SET read_at = datetime('now') WHERE thread_id = ? AND sender_role != 'user' AND read_at IS NULL"
  ).run(req.params.threadId);
  res.json({ messages: messagesFor(req.params.threadId) });
});

router.post('/conversations/:threadId/read', authenticateToken, (req, res) => {
  getOwnedThread(req.params.threadId, req.user);
  db.prepare(
    "UPDATE support_messages SET read_at = datetime('now') WHERE thread_id = ? AND sender_role != 'user' AND read_at IS NULL"
  ).run(req.params.threadId);
  res.json({ success: true });
});

router.post('/conversations/:threadId/messages', authenticateToken, writeLimiter, (req, res) => {
  const thread = getOwnedThread(req.params.threadId, req.user);
  if (thread.status === 'closed') throw new AppError(409, 'This conversation is closed');
  const text = readText(req.body?.text);
  if (!text) throw new AppError(400, 'Message is required');
  if (text.length > 2000) throw new AppError(400, 'Message must be 2000 characters or fewer');

  const message = insertMessage(thread.id, req.user.id, 'user', text);
  notifyAdmins(getThread(thread.id), text);
  broadcast(req, thread.id, message);
  const auto = autoReply(getThread(thread.id), text, false);
  if (auto) broadcast(req, thread.id, auto);
  res.status(201).json({ message, autoReply: auto });
});

router.post('/conversations/:threadId/handoff', authenticateToken, (req, res) => {
  const thread = getOwnedThread(req.params.threadId, req.user);
  if (thread.status === 'closed') throw new AppError(409, 'This conversation is closed');
  db.prepare("UPDATE support_tickets SET handoff = 1, updated_at = datetime('now') WHERE id = ?").run(thread.id);
  const message = insertMessage(thread.id, BOT_ID, 'bot', "You're in the queue for a support agent. We'll reply here as soon as we can.");
  notifyAdmins(getThread(thread.id), 'Human support requested');
  broadcast(req, thread.id, message);
  res.json({ message });
});

adminRouter.get('/conversations', adminAuth, (req, res) => {
  const status = String(req.query.status || 'all');
  const where = status === 'open' || status === 'closed' ? 'WHERE t.status = ?' : '';
  const params = where ? [status] : [];
  const rows = db.prepare(
    `SELECT t.*, u.name as user_name, u.avatar as user_avatar FROM support_tickets t JOIN users u ON u.id = t.user_id ${where} ORDER BY COALESCE(t.last_message_at, t.created_at) DESC LIMIT 100`
  ).all(...params);
  res.json({ conversations: rows.map((row) => threadView(row, 'admin')) });
});

adminRouter.get('/stats', adminAuth, (req, res) => {
  const open = db.prepare("SELECT COUNT(*) as count FROM support_tickets WHERE status = 'open'").get();
  const unread = db.prepare(
    "SELECT COUNT(*) as count FROM support_messages m JOIN support_tickets t ON t.id = m.thread_id WHERE m.read_at IS NULL AND m.sender_role = 'user'"
  ).get();
  res.json({ open: open?.count || 0, unread: unread?.count || 0 });
});

adminRouter.get('/conversations/:threadId/messages', adminAuth, (req, res) => {
  getThread(req.params.threadId);
  db.prepare(
    "UPDATE support_messages SET read_at = datetime('now') WHERE thread_id = ? AND sender_role = 'user' AND read_at IS NULL"
  ).run(req.params.threadId);
  res.json({ messages: messagesFor(req.params.threadId) });
});

adminRouter.post('/conversations/:threadId/messages', adminAuth, (req, res) => {
  const thread = getThread(req.params.threadId);
  const text = readText(req.body?.text);
  if (!text) throw new AppError(400, 'Message is required');
  if (text.length > 2000) throw new AppError(400, 'Message must be 2000 characters or fewer');
  db.prepare(
    "UPDATE support_tickets SET assigned_admin_id = ?, status = 'open', updated_at = datetime('now') WHERE id = ?"
  ).run(req.adminId, thread.id);
  const message = insertMessage(thread.id, req.adminId, 'admin', text);
  broadcast(req, thread.id, message);
  if (thread.user_id !== req.adminId) {
    notify(thread.user_id, 'support', 'Reply from TradeHub Support', text.slice(0, 160), { threadId: thread.id });
  }
  res.status(201).json({ message });
});

adminRouter.put('/conversations/:threadId', adminAuth, (req, res) => {
  const thread = getThread(req.params.threadId);
  const status = req.body?.status;
  if (status !== 'open' && status !== 'closed') throw new AppError(400, 'Status must be open or closed');
  db.prepare("UPDATE support_tickets SET status = ?, updated_at = datetime('now') WHERE id = ?").run(status, thread.id);
  res.json({ conversation: threadView(getThread(thread.id), 'admin') });
});

export { adminRouter };
export default router;
