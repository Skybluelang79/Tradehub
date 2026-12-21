import { io } from 'socket.io-client';

// Same-origin API (Netlify Functions) => sockets target the page origin.
// VITE_API_URL pointing at a separate, socket-capable backend (Render/Railway/
// Fly/Docker) => target that host, so real-time chat reaches the server that
// actually holds the connection. Hosts that cannot hold sockets set
// VITE_DISABLE_SOCKET=true and fall back to REST polling.
const HOSTED_API_URL = 'https://tradehub-0ubw.onrender.com/api';
const IS_GITHUB_PAGES = typeof window !== 'undefined' && /(^|\.)github\.io$/i.test(window.location.hostname);
const API_BASE = import.meta.env.VITE_API_URL || (IS_GITHUB_PAGES ? HOSTED_API_URL : '/api');

function resolveSocketUrl() {
  if (/^https?:\/\//i.test(API_BASE)) {
    try {
      return new URL(API_BASE).origin;
    } catch {
      // fall through to same-origin
    }
  }
  return window.location.origin;
}

const SOCKET_URL = resolveSocketUrl();
const SOCKET_DISABLED = import.meta.env.VITE_DISABLE_SOCKET === 'true';

let socket = null;

export function connectSocket(token) {
  if (SOCKET_DISABLED) return null;
  // Reuse the existing instance. Creating a fresh socket whenever the current
  // one is transiently disconnected orphaned the old one along with every
  // listener registered against it.
  if (socket) {
    if (token && socket.auth?.token !== token) {
      socket.auth = { token };
      if (socket.connected) socket.disconnect();
    }
    if (!socket.connected && !socket.active) socket.connect();
    return socket;
  }

  socket = io(SOCKET_URL, {
    auth: { token },
    transports: ['websocket', 'polling'],
  });

  socket.on('connect', () => {
    console.log('Socket connected');
  });

  socket.on('connect_error', (err) => {
    console.error('Socket connection error:', err.message);
  });

  return socket;
}

export function disconnectSocket() {
  if (socket) {
    socket.disconnect();
    socket = null;
  }
}

export function getSocket() {
  return socket;
}

export function joinConversation(conversationId) {
  socket?.emit('join_conversation', conversationId);
}

export function leaveConversation(conversationId) {
  socket?.emit('leave_conversation', conversationId);
}

export function sendMessage(
  conversationId,
  text,
  options = {}
) {
  socket?.emit('send_message', {
    conversationId,
    text: options.encrypted ? '' : text,
    encrypted: !!options.encrypted,
    ciphertext: options.ciphertext || null,
    iv: options.iv || null,
    type: options.type || 'text',
    channel: options.channel || 'main',
    attachments: options.attachments || [],
    replyTo: options.replyTo || null,
  });
}

export function pinMessage(conversationId, messageId) {
  socket?.emit('pin_message', { conversationId, messageId });
}

export function unpinMessage(conversationId, messageId) {
  socket?.emit('pin_message', { conversationId, messageId, pinned: false });
}

export function muteConversation(conversationId) {
  socket?.emit('mute_conversation', { conversationId });
}

export function unmuteConversation(conversationId) {
  socket?.emit('mute_conversation', { conversationId, muted: false });
}

export function blockUser(conversationId, userId) {
  socket?.emit('block_user', { conversationId, userId });
}

export function reportUser(conversationId, reason, description = '') {
  socket?.emit('report_user', { conversationId, reason, description });
}

export function exportConversation(conversationId) {
  socket?.emit('export_conversation', { conversationId });
}

export function startTyping(conversationId) {
  socket?.emit('typing_start', conversationId);
}

export function stopTyping(conversationId) {
  socket?.emit('typing_stop', conversationId);
}

export function markRead(conversationId) {
  socket?.emit('mark_read', conversationId);
}

export function callUser(conversationId, kind, callId) {
  socket?.emit('call_user', { conversationId, kind, callId });
}

export function acceptCall(callId) {
  socket?.emit('call_accept', { callId });
}

export function rejectCall(callId) {
  socket?.emit('call_reject', { callId });
}

export function cancelCall(callId) {
  socket?.emit('call_cancel', { callId });
}

export function endCall(callId) {
  socket?.emit('call_end', { callId });
}

export function sendRtcOffer(callId, offer) {
  socket?.emit('rtc_offer', { callId, offer });
}

export function sendRtcAnswer(callId, answer) {
  socket?.emit('rtc_answer', { callId, answer });
}

export function sendRtcIce(callId, candidate) {
  socket?.emit('rtc_ice', { callId, candidate });
}

export function onNewMessage(callback) {
  socket?.on('new_message', callback);
  return () => socket?.off('new_message', callback);
}

export function onMessageNotification(callback) {
  socket?.on('message_notification', callback);
  return () => socket?.off('message_notification', callback);
}

export function onUserTyping(callback) {
  socket?.on('user_typing', callback);
  return () => socket?.off('user_typing', callback);
}

export function onStopTyping(callback) {
  socket?.on('user_stop_typing', callback);
  return () => socket?.off('user_stop_typing', callback);
}

export function onOnlineUsers(callback) {
  socket?.on('online_users', callback);
  return () => socket?.off('online_users', callback);
}

export function onMessagesRead(callback) {
  socket?.on('messages_read', callback);
  return () => socket?.off('messages_read', callback);
}

export function onMessagesDelivered(callback) {
  socket?.on('messages_delivered', callback);
  return () => socket?.off('messages_delivered', callback);
}

export function onConversationError(callback) {
  socket?.on('conversation_error', callback);
  return () => socket?.off('conversation_error', callback);
}

export function onIncomingCall(callback) {
  socket?.on('incoming_call', callback);
  return () => socket?.off('incoming_call', callback);
}

export function onCallUnavailable(callback) {
  socket?.on('call_unavailable', callback);
  return () => socket?.off('call_unavailable', callback);
}

export function onCallAccepted(callback) {
  socket?.on('call_accepted', callback);
  return () => socket?.off('call_accepted', callback);
}

export function onCallRejected(callback) {
  socket?.on('call_rejected', callback);
  return () => socket?.off('call_rejected', callback);
}

export function onCallCancelled(callback) {
  socket?.on('call_cancelled', callback);
  return () => socket?.off('call_cancelled', callback);
}

export function onCallEnded(callback) {
  socket?.on('call_ended', callback);
  return () => socket?.off('call_ended', callback);
}

export function onRtcOffer(callback) {
  socket?.on('rtc_offer', callback);
  return () => socket?.off('rtc_offer', callback);
}

export function onRtcAnswer(callback) {
  socket?.on('rtc_answer', callback);
  return () => socket?.off('rtc_answer', callback);
}

export function onRtcIce(callback) {
  socket?.on('rtc_ice', callback);
  return () => socket?.off('rtc_ice', callback);
}

export function joinSupportThread(threadId) {
  socket?.emit('support_join', threadId);
}

export function leaveSupportThread(threadId) {
  socket?.emit('support_leave', threadId);
}

export function supportTyping(threadId) {
  socket?.emit('support_typing', { threadId });
}

export function onSupportMessage(callback) {
  socket?.on('support_message', callback);
  return () => socket?.off('support_message', callback);
}

export function onSupportTyping(callback) {
  socket?.on('support_typing', callback);
  return () => socket?.off('support_typing', callback);
}

export function createSupportSocket(token) {
  if (!token || SOCKET_DISABLED) return null;
  return io(SOCKET_URL, {
    auth: { token },
    transports: ['websocket', 'polling'],
  });
}