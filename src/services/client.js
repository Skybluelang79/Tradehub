const HOSTED_API_URL = 'https://tradehub-0ubw.onrender.com/api';
const IS_GITHUB_PAGES = typeof window !== 'undefined' && /(^|\.)github\.io$/i.test(window.location.hostname);
const API_BASE = import.meta.env.VITE_API_URL || (IS_GITHUB_PAGES ? HOSTED_API_URL : '/api');

let authToken = null;
let refreshPromise = null;

try { localStorage.removeItem('tradehub_token'); } catch {}

function setToken(token) {
  authToken = token || null;
}

function getToken() {
  return authToken;
}

function getCsrfToken() {
  const m = document.cookie.match(/(?:^|; )th_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '';
}

function newCheckoutKey() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `chk-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function checkoutHeaders(key) {
  return key ? { 'Idempotency-Key': key } : {};
}

async function refreshSession() {
  if (!refreshPromise) {
    refreshPromise = fetch(`${API_BASE}/auth/refresh`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': getCsrfToken() },
      body: JSON.stringify({}),
    }).then(async (res) => {
      const data = await res.json().catch(() => null);
      if (!res.ok) throw new Error((data && data.error) || 'Session refresh failed');
      if (data?.token) setToken(data.token);
      return data;
    }).finally(() => { refreshPromise = null; });
  }
  return refreshPromise;
}

async function request(path, options = {}, retried = false) {
  const headers = { 'Content-Type': 'application/json', ...options.headers };
  const isAdmin = !!options.asAdmin;
  const token = isAdmin ? (localStorage.getItem('tradehub_admin_token') || null) : authToken;
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const method = (options.method || 'GET').toUpperCase();
  if (!isAdmin && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    const csrf = getCsrfToken();
    if (csrf) headers['X-CSRF-Token'] = csrf;
  }

  const res = await fetch(`${API_BASE}${path}`, { credentials: options.credentials || 'include', ...options, headers });
  const text = await res.text();
  let data = null;
  if (text) { try { data = JSON.parse(text); } catch { data = null; } }

  if (!res.ok) {
    if (isAdmin && res.status === 401) {
      localStorage.removeItem('tradehub_admin_token');
      window.dispatchEvent(new CustomEvent('adminSessionExpired'));
    }
    if (!isAdmin && !options.skipAuthHandling && res.status === 401 && !retried && !path.startsWith('/auth/refresh') && !path.startsWith('/auth/login') && !path.startsWith('/auth/signup')) {
      try {
        await refreshSession();
        return request(path, options, true);
      } catch {
        setToken(null);
        window.dispatchEvent(new CustomEvent('authSessionExpired'));
      }
    } else if (!isAdmin && !options.skipAuthHandling && res.status === 401 && token) {
      setToken(null);
      window.dispatchEvent(new CustomEvent('authSessionExpired'));
    }
    const error = new Error((data && data.error) || `Request failed: ${res.status}`);
    error.status = res.status;
    error.code = data?.code;
    error.data = data;
    throw error;
  }
  return data;
}

function adminRequest(path, options = {}) {
  return request(path, { ...options, asAdmin: true });
}

async function adminDownload(path, filename) {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { Authorization: `Bearer ${localStorage.getItem('tradehub_admin_token') || ''}` },
  });
  if (!res.ok) {
    let message = `Download failed: ${res.status}`;
    try {
      const data = await res.json();
      if (data?.error) message = data.error;
    } catch {}
    throw new Error(message);
  }
  const blob = await res.blob();
  if (!blob.size) throw new Error('Download failed: the server returned an empty file');
  const disposition = res.headers.get('Content-Disposition') || '';
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = match?.[1] || filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function adminUpload(path, file) {
  const res = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${localStorage.getItem('tradehub_admin_token') || ''}`,
      'Content-Type': 'application/octet-stream',
    },
    body: file,
  });
  const text = await res.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {}
  }
  if (!res.ok) throw new Error((data && data.error) || `Upload failed: ${res.status}`);
  return data;
}

async function authedFetch(path, options = {}, retried = false) {
  const headers = { ...(options.headers || {}) };
  const method = (options.method || 'GET').toUpperCase();
  if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    const csrf = getCsrfToken();
    if (csrf) headers['X-CSRF-Token'] = csrf;
  }
  const res = await fetch(`${API_BASE}${path}`, { ...options, method, headers, credentials: 'include' });
  if (res.status === 401 && !retried) {
    try {
      await refreshSession();
      return authedFetch(path, options, true);
    } catch {
      setToken(null);
      window.dispatchEvent(new CustomEvent('authSessionExpired'));
    }
  }
  return res;
}

export { setToken, getToken, newCheckoutKey };

export const api = {
  newCheckoutKey,
  auth: {
    signup: (data) => request('/auth/signup', { method: 'POST', body: JSON.stringify(data) }),
    login: (data) => request('/auth/login', { method: 'POST', body: JSON.stringify(data) }),
    refresh: () => request('/auth/refresh', { method: 'POST', body: JSON.stringify({}) }),
    logout: () => request('/auth/logout', { method: 'POST', body: JSON.stringify({}) }),
    social: (data) => request('/auth/social', { method: 'POST', body: JSON.stringify(data) }),
    firebaseSignup: (data) => request('/firebase/signup', { method: 'POST', body: JSON.stringify(data) }),
    firebaseLink: (data) => request('/firebase/link', { method: 'POST', body: JSON.stringify(data) }),
    me: () => request('/auth/me'),
    updateProfile: (data) => request('/auth/me', { method: 'PUT', body: JSON.stringify(data) }),
    changePassword: (data) => request('/auth/change-password', { method: 'PUT', body: JSON.stringify(data) }),
    forgotPassword: (data) => request('/auth/forgot-password', { method: 'POST', body: JSON.stringify(data) }),
    resetPassword: (data) => request('/auth/reset-password', { method: 'POST', body: JSON.stringify(data) }),
    verifyEmail: (token) => request('/auth/verify-email', { method: 'POST', body: JSON.stringify({ token }) }),
    resendVerification: () => request('/auth/resend-verification', { method: 'POST' }),
    deleteAccount: (data) => request('/auth/me', { method: 'DELETE', body: JSON.stringify(data) }),
    verifyTwoFactorLogin: (data) => request('/auth/2fa/verify-login', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorStatus: () => request('/auth/2fa/status'),
    twoFactorSetup: () => request('/auth/2fa/setup', { method: 'POST' }),
    twoFactorEnable: (code) => request('/auth/2fa/enable', { method: 'POST', body: JSON.stringify({ code }) }),
    twoFactorDisable: (data) => request('/auth/2fa/disable', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorBackupCodes: (data) => request('/auth/2fa/backup-codes', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorRequestEmail: (data) => request('/auth/2fa/request-email', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorEnrollSetup: (data) => request('/auth/2fa/enroll-setup', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorEnrollConfirm: (data) => request('/auth/2fa/enroll-confirm', { method: 'POST', body: JSON.stringify(data) }),
    getStore: () => request('/auth/store'),
    updateStore: (data) => request('/auth/store', { method: 'PUT', body: JSON.stringify(data) }),
  },

  phoneAuth: {
    requestCode: (phone) => request('/phone-auth/request-code', { method: 'POST', body: JSON.stringify({ phone }) }),
    verify: (data) => request('/phone-auth/verify', { method: 'POST', body: JSON.stringify(data) }),
    signupRequestCode: (phone) => request('/phone-auth/signup/request-code', { method: 'POST', body: JSON.stringify({ phone }) }),
    signupVerify: (data) => request('/phone-auth/signup/verify', { method: 'POST', body: JSON.stringify(data) }),
    link: (phone) => request('/phone-auth/link', { method: 'POST', body: JSON.stringify({ phone }) }),
    linkVerify: (data) => request('/phone-auth/link/verify', { method: 'POST', body: JSON.stringify(data) }),
    unlink: () => request('/phone-auth/link', { method: 'DELETE' }),
    status: () => request('/phone-auth/status'),
  },

  webauthn: {
    registerOptions: () => request('/webauthn/register/options', { method: 'POST' }),
    registerVerify: (payload) => request('/webauthn/register/verify', { method: 'POST', body: JSON.stringify(payload) }),
    loginOptions: (email) => request('/webauthn/login/options', { method: 'POST', body: JSON.stringify({ email }) }),
    loginVerify: (payload) => request('/webauthn/login/verify', { method: 'POST', body: JSON.stringify(payload) }),
    credentials: () => request('/webauthn/credentials'),
    removeCredential: (id) => request(`/webauthn/credentials/${id}`, { method: 'DELETE' }),
  },

  settings: {
    get: () => request('/settings'),
    update: (data) => request('/settings', { method: 'PUT', body: JSON.stringify(data) }),
  },

  items: {
    list: (params = {}) => {
      const qs = new URLSearchParams(params).toString();
      return request(`/items?${qs}`);
    },
    get: (id) => request(`/items/${id}`),
    create: (data) => request('/items', { method: 'POST', body: JSON.stringify(data) }),
    update: (id, data) => request(`/items/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    renew: (id) => request(`/items/${id}/renew`, { method: 'POST' }),
    delete: (id) => request(`/items/${id}`, { method: 'DELETE' }),
    favorite: (id) => request(`/items/${id}/favorite`, { method: 'POST' }),
    favorites: () => request('/items/favorites'),
    bid: (id, amount) => request(`/items/${id}/bid`, { method: 'POST', body: JSON.stringify({ amount }) }),
    bids: (id) => request(`/items/${id}/bids`),
    byUser: (userId) => request(`/items/user/${userId}`),
    drafts: (userId) => request(`/items/user/${userId}/drafts`),
    bulkUpdate: (ids, updates) => request('/items/bulk/update', { method: 'PUT', body: JSON.stringify({ ids, updates }) }),
    bulkDelete: (ids) => request('/items/bulk/delete', { method: 'POST', body: JSON.stringify({ ids }) }),
  },

  chat: {
    conversations: () => request('/chat'),
    create: (itemId, sellerId) => request('/chat', { method: 'POST', body: JSON.stringify({ itemId, sellerId }) }),
    messages: (convId) => request(`/chat/${convId}/messages`),
    send: (convId, text, options = {}) => request(`/chat/${convId}/messages`, {
      method: 'POST',
      body: JSON.stringify({
        text: options.encrypted ? '' : text,
        type: options.type || 'text',
        channel: options.channel || 'main',
        encrypted: !!options.encrypted,
        ciphertext: options.ciphertext || null,
        iv: options.iv || null,
        attachments: options.attachments || [],
        replyTo: options.replyTo || null,
      }),
    }),
    unreadCount: () => request('/chat/unread/count'),
    search: (q) => request(`/chat/search?q=${encodeURIComponent(q)}`),
    searchInConversation: (convId, q) => request(`/chat/${convId}/search?q=${encodeURIComponent(q)}`),
    exportConversation: (convId) => request(`/chat/${convId}/export`),
    conversationAttachments: (convId) => request(`/chat/${convId}/attachments`),
    settings: (convId) => request(`/chat/${convId}/settings`),
    updateSettings: (convId, data) => request(`/chat/${convId}/settings`, { method: 'PUT', body: JSON.stringify(data) }),
    unsend: (convId, messageId) => request(`/chat/${convId}/unsend`, { method: 'POST', body: JSON.stringify({ messageId }) }),
    savePublicKey: (publicKey) => request('/chat/public-key', { method: 'PUT', body: JSON.stringify({ publicKey }) }),
    peerPublicKey: (convId) => request(`/chat/${convId}/peer-public-key`),
  },

  payments: {
    cart: {
      get: () => request('/payments/cart'),
      add: (itemId, quantity = 1) => request('/payments/cart', { method: 'POST', body: JSON.stringify({ itemId, quantity }) }),
      update: (itemId, quantity) => request(`/payments/cart/${itemId}`, { method: 'PUT', body: JSON.stringify({ quantity }) }),
      remove: (itemId) => request(`/payments/cart/${itemId}`, { method: 'DELETE' }),
      clear: () => request('/payments/cart', { method: 'DELETE' }),
      checkout: (data, key) => request('/payments/cart/checkout', { method: 'POST', body: JSON.stringify(data), headers: checkoutHeaders(key) }),
      quote: (data) => request('/payments/cart/quote', { method: 'POST', body: JSON.stringify(data) }),
    },
    methods: () => request('/payments/methods'),
    addMethod: (data) => request('/payments/methods', { method: 'POST', body: JSON.stringify(data) }),
    tokenizeCard: () => request('/payments/methods/tokenize', { method: 'POST' }),
    verifyTokenize: (reference, data) => request(`/payments/methods/tokenize/${reference}`, { method: 'POST', body: JSON.stringify(data || {}) }),
    setDefault: (id) => request(`/payments/methods/${id}/default`, { method: 'PUT' }),
    removeMethod: (id) => request(`/payments/methods/${id}`, { method: 'DELETE' }),
    wallet: () => request('/payments/wallet'),
    options: () => request('/payments/options'),
    microOptions: () => request('/payments/micro/options'),
    purchaseBoost: (data) => request('/payments/micro/boost', { method: 'POST', body: JSON.stringify(data) }),
    purchaseTrustedBadge: () => request('/payments/micro/trusted-badge', { method: 'POST' }),
    issueGiftCards: (data) => adminRequest('/payments/gift-cards/issue', { method: 'POST', body: JSON.stringify(data) }),
    redeemGiftCard: (code) => request('/payments/gift-cards/redeem', { method: 'POST', body: JSON.stringify({ code }) }),
    giftCardBrands: () => request('/payments/gift-cards/brands'),
    giftCardMall: () => request('/payments/gift-cards/mall'),
    giftCardQuote: (data) => request('/payments/gift-cards/quote', { method: 'POST', body: JSON.stringify(data) }),
    purchaseGiftCard: (data) => request('/payments/gift-cards/purchase-intent', { method: 'POST', body: JSON.stringify(data) }),
    verifyGiftCardPurchase: (reference) => request(`/payments/gift-cards/purchase/verify/${reference}`, { method: 'POST' }),
    submitGiftCardDesign: (data) => request('/payments/gift-cards/designs', { method: 'POST', body: JSON.stringify(data) }),
    giftCardDesigns: (params) => adminRequest(`/payments/gift-cards/designs?status=${params?.status || 'all'}`),
    updateGiftCardDesign: (id, status) => adminRequest(`/payments/gift-cards/designs/${id}/status`, { method: 'PUT', body: JSON.stringify({ status }) }),
    allGiftCardBrands: () => adminRequest('/payments/gift-cards/brands/all'),
    createGiftCardBrand: (data) => adminRequest('/payments/gift-cards/brands', { method: 'POST', body: JSON.stringify(data) }),
    updateGiftCardBrand: (id, data) => adminRequest(`/payments/gift-cards/brands/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    deleteGiftCardBrand: (id) => adminRequest(`/payments/gift-cards/brands/${id}`, { method: 'DELETE' }),
    giftCardAnalytics: () => adminRequest('/payments/gift-cards/analytics'),
    giftCardList: (params) => adminRequest(`/payments/gift-cards/list?status=${params?.status || 'all'}&limit=${params?.limit || 50}`),
    voidGiftCard: (id) => adminRequest(`/payments/gift-cards/${id}/void`, { method: 'POST' }),
    resetGiftCard: (id) => adminRequest(`/payments/gift-cards/${id}/reset`, { method: 'POST' }),
    confirmFunds: (txnId) => adminRequest(`/payments/admin/fund-confirmed/${txnId}`, { method: 'POST' }),
    createIntent: (data, key) => request('/payments/create-intent', { method: 'POST', body: JSON.stringify(data), headers: checkoutHeaders(key) }),
    bankTransfer: (reference) => request(`/payments/bank-transfer/${reference}`),
    verify: (reference) => request(`/payments/verify/${reference}`, { method: 'POST' }),
    confirm: (txnId) => request(`/payments/confirm/${txnId}`, { method: 'POST' }),
    confirmReceipt: (txnId) => request(`/payments/transactions/${txnId}/confirm-receipt`, { method: 'POST' }),
    receipt: (txnId) => request(`/payments/transactions/${txnId}`),
    transactions: (filter) => request(`/payments/transactions?filter=${filter || 'all'}`),
    sellerAnalytics: () => request('/payments/analytics/seller'),
    refund: (txnId) => request(`/payments/refund/${txnId}`, { method: 'POST' }),
  },

  addresses: {
    list: () => request('/addresses'),
    create: (data) => request('/addresses', { method: 'POST', body: JSON.stringify(data) }),
    update: (id, data) => request(`/addresses/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    setDefault: (id) => request(`/addresses/${id}/default`, { method: 'POST' }),
    remove: (id) => request(`/addresses/${id}`, { method: 'DELETE' }),
  },

  orders: {
    list: (role = 'all') => request(`/orders?role=${role}`),
    get: (id) => request(`/orders/${id}`),
    ship: (id, data) => request(`/orders/${id}/shipments`, { method: 'POST', body: JSON.stringify(data) }),
    updateShipment: (id, shipmentId, data) => request(`/orders/${id}/shipments/${shipmentId}`, { method: 'PUT', body: JSON.stringify(data) }),
    confirmDelivery: (id) => request(`/orders/${id}/confirm-delivery`, { method: 'POST' }),
  },

  meetups: {
    list: () => request('/meetups'),
    forTransaction: (txnId) => request(`/meetups/transaction/${txnId}`),
    create: (data) => request('/meetups', { method: 'POST', body: JSON.stringify(data) }),
    accept: (id) => request(`/meetups/${id}/accept`, { method: 'POST' }),
    decline: (id) => request(`/meetups/${id}/decline`, { method: 'POST' }),
    complete: (id) => request(`/meetups/${id}/complete`, { method: 'POST' }),
    cancel: (id) => request(`/meetups/${id}/cancel`, { method: 'POST' }),
  },

  returns: {
    list: (filter = 'all') => request(`/returns?filter=${filter}`),
    create: (data) => request('/returns', { method: 'POST', body: JSON.stringify(data) }),
    get: (id) => request(`/returns/${id}`),
    approve: (id, note = '') => request(`/returns/${id}/approve`, { method: 'POST', body: JSON.stringify({ note }) }),
    decline: (id, note = '') => request(`/returns/${id}/decline`, { method: 'POST', body: JSON.stringify({ note }) }),
    complete: (id) => request(`/returns/${id}/complete`, { method: 'POST' }),
    cancel: (id) => request(`/returns/${id}/cancel`, { method: 'POST' }),
  },

  trust: {
    public: (userId) => request(`/trust/users/${userId}`),
    me: () => request('/trust/me'),
    strikes: () => request('/trust/strikes'),
    createStrike: (data) => request('/trust/strikes', { method: 'POST', body: JSON.stringify(data) }),
    appeal: (strikeId, data) => request(`/trust/strikes/${strikeId}/appeal`, { method: 'POST', body: JSON.stringify(data) }),
    appeals: () => request('/trust/appeals'),
    resolveAppeal: (id, data) => request(`/trust/appeals/${id}/resolve`, { method: 'POST', body: JSON.stringify(data) }),
  },

  listings: {
    attributes: (itemId) => request(`/items/${itemId}/attributes`),
    saveAttributes: (itemId, attributes) => request(`/items/${itemId}/attributes`, {
      method: 'POST',
      body: JSON.stringify({ attributes }),
    }),
    deleteAttribute: (itemId, name) => request(`/items/${itemId}/attributes/${encodeURIComponent(name)}`, { method: 'DELETE' }),
    comps: (itemId) => request(`/items/${itemId}/comps`),
  },

  paymentEvents: {
    list: (params = {}) => request(`/payments/events?${new URLSearchParams(params).toString()}`),
    forTransaction: (txnId) => request(`/payments/events/transaction/${txnId}`),
  },

  disputes: {
    open: (data) => request('/disputes', { method: 'POST', body: JSON.stringify(data) }),
    list: () => request('/disputes'),
    get: (id) => request(`/disputes/${id}`),
    adminGet: (id) => adminRequest(`/disputes/${id}`),
    evidence: (id, data) => request(`/disputes/${id}/evidence`, { method: 'POST', body: JSON.stringify(data) }),
    all: () => adminRequest('/disputes'),
    resolve: (id, data) => adminRequest(`/disputes/${id}/resolve`, { method: 'PUT', body: JSON.stringify(data) }),
  },

  subscription: {
    current: () => request('/subscription/current'),
    plans: () => request('/subscription/plans'),
    benefits: () => request('/subscription/benefits'),
    upgrade: (plan) => request('/subscription/upgrade', { method: 'POST', body: JSON.stringify({ plan }) }),
    verifyUpgrade: (reference) => request(`/subscription/upgrade/verify/${reference}`),
    cancel: () => request('/subscription/cancel', { method: 'POST' }),
  },

  payouts: {
    balance: () => request('/payouts/balance'),
    list: () => request('/payouts'),
    banks: (country = 'africa') => request(`/payouts/banks${country ? `?country=${encodeURIComponent(country)}` : ''}`),
    request: (data) => request('/payouts', { method: 'POST', body: JSON.stringify(data) }),
    cancel: (id) => request(`/payouts/${id}/cancel`, { method: 'POST' }),
    all: () => adminRequest('/payouts/all'),
    updateStatus: (id, data) => adminRequest(`/payouts/${id}/status`, { method: 'PUT', body: JSON.stringify(data) }),
  },

  reviews: {
    forUser: (userId) => request(`/reviews/user/${userId}`),
    create: (data) => request('/reviews', { method: 'POST', body: JSON.stringify(data) }),
  },

  storefront: {
    bySlug: (slug) => request(`/store/${encodeURIComponent(slug)}`),
  },

  follows: {
    storefront: (userId) => request(`/follows/storefront/${userId}`),
    status: (userId) => request(`/follows/status/${userId}`),
    follow: (userId) => request(`/follows/${userId}/follow`, { method: 'POST' }),
    unfollow: (userId) => request(`/follows/${userId}/follow`, { method: 'DELETE' }),
  },

  notifications: {
    list: () => request('/notifications'),
    unreadCount: () => request('/notifications/unread/count'),
    markRead: (id) => request(`/notifications/${id}/read`, { method: 'PUT' }),
    markAllRead: () => request('/notifications/read-all', { method: 'PUT' }),
  },

  searches: {
    list: () => request('/searches'),
    create: (data) => request('/searches', { method: 'POST', body: JSON.stringify(data) }),
    update: (id, data) => request(`/searches/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    remove: (id) => request(`/searches/${id}`, { method: 'DELETE' }),
  },

  templates: {
    list: () => request('/templates'),
    create: (data) => request('/templates', { method: 'POST', body: JSON.stringify(data) }),
    delete: (id) => request(`/templates/${id}`, { method: 'DELETE' }),
  },

  reports: {
    create: (data) => request('/reports', { method: 'POST', body: JSON.stringify(data) }),
    list: () => request('/reports'),
    resolve: (id, action) => request(`/reports/${id}/resolve`, { method: 'PUT', body: JSON.stringify({ action }) }),
    reportUser: (data) => request('/reports/user', { method: 'POST', body: JSON.stringify(data) }),
  },

  blocking: {
    block: (userId) => request('/block', { method: 'POST', body: JSON.stringify({ userId }) }),
    unblock: (userId) => request('/unblock', { method: 'POST', body: JSON.stringify({ userId }) }),
    list: () => request('/blocked'),
    check: (userId) => request(`/check/${userId}`),
  },

  support: {
    create: (data) => request('/reports/support', { method: 'POST', body: JSON.stringify(data) }),
    list: () => request('/reports/support'),
    faq: () => request('/support/faq'),
    conversations: () => request('/support/conversations'),
    createConversation: (data) => request('/support/conversations', { method: 'POST', body: JSON.stringify(data) }),
    messages: (threadId) => request(`/support/conversations/${threadId}/messages`),
    send: (threadId, text) => request(`/support/conversations/${threadId}/messages`, { method: 'POST', body: JSON.stringify({ text }) }),
    handoff: (threadId) => request(`/support/conversations/${threadId}/handoff`, { method: 'POST' }),
    read: (threadId) => request(`/support/conversations/${threadId}/read`, { method: 'POST' }),
    unreadCount: () => request('/support/unread/count'),
  },

  offers: {
    create: (data) => request('/offers', { method: 'POST', body: JSON.stringify(data) }),
    incoming: () => request('/offers/incoming'),
    outgoing: () => request('/offers/outgoing'),
    byItem: (itemId) => request(`/offers/item/${itemId}`),
    accept: (id) => request(`/offers/${id}/accept`, { method: 'POST' }),
    decline: (id, note = '') => request(`/offers/${id}/decline`, { method: 'POST', body: JSON.stringify({ note }) }),
    counter: (id, data) => request(`/offers/${id}/counter`, { method: 'POST', body: JSON.stringify(data) }),
    cancel: (id) => request(`/offers/${id}/cancel`, { method: 'POST' }),
  },

  verification: {
    status: () => request('/verification/status'),
    submit: (data) => request('/verification', { method: 'POST', body: JSON.stringify(data) }),
  },

  admin: {
    login: (data) => request('/admin/login', { method: 'POST', body: JSON.stringify(data) }),
    verifyTwoFactor: (data) => request('/admin/2fa/verify-login', { method: 'POST', body: JSON.stringify(data) }),
    requestTwoFactorEmail: (data) => request('/admin/2fa/request-email', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorSetup: (data) => request('/admin/2fa/setup', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorEnable: (data) => request('/admin/2fa/enable', { method: 'POST', body: JSON.stringify(data) }),
    twoFactorStatus: () => adminRequest('/admin/2fa/status'),
    twoFactorDisable: (data) => adminRequest('/admin/2fa/disable', { method: 'POST', body: JSON.stringify(data) }),
    dashboard: () => adminRequest('/admin/dashboard'),
    users: (params = {}) => adminRequest(`/admin/users?${new URLSearchParams(params).toString()}`),
    userDetail: (id) => adminRequest(`/admin/users/${id}`),
    verifyUser: (id) => adminRequest(`/admin/users/${id}/verify`, { method: 'PUT' }),
    updateUserStatus: (id, status, reason = '') => adminRequest(`/admin/users/${id}/status`, { method: 'PUT', body: JSON.stringify({ status, reason }) }),
    toggleAdmin: (id) => adminRequest(`/admin/users/${id}/promote`, { method: 'PUT' }),
    resetPassword: (id) => adminRequest(`/admin/users/${id}/reset-password`, { method: 'POST' }),
    deleteUser: (id) => adminRequest(`/admin/users/${id}`, { method: 'DELETE' }),
    listings: (params = {}) => adminRequest(`/admin/listings?${new URLSearchParams(params).toString()}`),
    updateListingStatus: (id, status) => adminRequest(`/admin/listings/${id}/status`, { method: 'PUT', body: JSON.stringify({ status }) }),
    transactions: (params = {}) => adminRequest(`/admin/transactions?${new URLSearchParams(params).toString()}`),
    reports: (params = {}) => adminRequest(`/admin/reports?${new URLSearchParams(params).toString()}`),
    resolveReport: (id, action) => adminRequest(`/admin/reports/${id}/resolve`, { method: 'PUT', body: JSON.stringify({ action }) }),
    auditLogs: (params = {}) => adminRequest(`/admin/audit-logs?${new URLSearchParams(params).toString()}`),
    returns: () => adminRequest('/returns'),
    strikes: () => adminRequest('/trust/strikes'),
    appeals: () => adminRequest('/trust/appeals'),
    createStrike: (data) => adminRequest('/trust/strikes', { method: 'POST', body: JSON.stringify(data) }),
    resolveAppeal: (id, data) => adminRequest(`/trust/appeals/${id}/resolve`, { method: 'POST', body: JSON.stringify(data) }),
    paymentEvents: (limit = 200) => adminRequest(`/payments/events?limit=${limit}`),
    exportCsv: (kind) => adminDownload(`/admin/export/${kind}`, `${kind}-${Date.now()}.csv`),
    refundTransaction: (id) => adminRequest(`/admin/transactions/${id}/refund`, { method: 'POST' }),
    promotions: () => adminRequest('/admin/promotions'),
    createPromotion: (data) => adminRequest('/admin/promotions', { method: 'POST', body: JSON.stringify(data) }),
    updatePromotion: (id, data) => adminRequest(`/admin/promotions/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    deletePromotion: (id) => adminRequest(`/admin/promotions/${id}`, { method: 'DELETE' }),
    systemInfo: () => adminRequest('/admin/system-info'),
    broadcast: (data) => adminRequest('/admin/broadcast', { method: 'POST', body: JSON.stringify(data) }),
    settingsGet: () => adminRequest('/admin/settings'),
    settingsUpdate: (data) => adminRequest('/admin/settings', { method: 'PUT', body: JSON.stringify(data) }),
    backup: () => adminDownload('/admin/backup', `tradehub-backup-${Date.now()}.db`),
restore: (data) => adminRequest('/admin/backup', { method: 'POST', body: JSON.stringify({ data }) }),
    restoreFile: (file) => adminUpload('/admin/backup/raw', file),
    verifications: (params = {}) => adminRequest(`/admin/verifications?${new URLSearchParams(params).toString()}`),
    verificationApprove: (id) => adminRequest(`/admin/verifications/${id}/approve`, { method: 'POST' }),
    verificationReject: (id, note = '') => adminRequest(`/admin/verifications/${id}/reject`, { method: 'POST', body: JSON.stringify({ note }) }),
    supportConversations: (params = {}) => adminRequest(`/admin/support/conversations?${new URLSearchParams(params).toString()}`),
    supportStats: () => adminRequest('/admin/support/stats'),
    supportMessages: (threadId) => adminRequest(`/admin/support/conversations/${threadId}/messages`),
    supportSend: (threadId, text) => adminRequest(`/admin/support/conversations/${threadId}/messages`, { method: 'POST', body: JSON.stringify({ text }) }),
    supportUpdate: (threadId, status) => adminRequest(`/admin/support/conversations/${threadId}`, { method: 'PUT', body: JSON.stringify({ status }) }),
  },

  fcm: {
    saveToken: (token) => request('/fcm/fcm-token', { method: 'POST', body: JSON.stringify({ token }) }),
    removeToken: () => request('/fcm/fcm-token', { method: 'DELETE' }),
  },

  referrals: {
    my: () => request('/referrals/my'),
    generateCode: () => request('/referrals/code', { method: 'POST' }),
  },

  ai: {
    listing: (data) => request('/ai/listing', { method: 'POST', body: JSON.stringify(data) }),
    parse: (query) => request('/ai/parse', { method: 'POST', body: JSON.stringify({ query }) }),
    question: (itemId, question) => request('/ai/question', { method: 'POST', body: JSON.stringify({ itemId, question }) }),
    priceGuide: (itemId) => request('/ai/price-guide', { method: 'POST', body: JSON.stringify({ itemId }) }),
    recommendations: (params = {}) => request(`/ai/recommendations?${new URLSearchParams(params).toString()}`),
  },

  firebase: {
    sendEmail: (data) => request('/firebase/send-email', { method: 'POST', body: JSON.stringify(data) }),
    sendPush: (data) => request('/firebase/push', { method: 'POST', body: JSON.stringify(data) }),
  },

  upload: {
    images: async (files) => {
      const { compressImage } = await import('../utils/imageCompression');
      const formData = new FormData();
      for (const f of files) {
        let file = f;
        try { file = await compressImage(f, { maxWidth: 1280, maxHeight: 1280, quality: 0.82 }); } catch {}
        formData.append('images', file);
      }
      const r = await authedFetch('/upload', {
        method: 'POST',
        body: formData,
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `Upload failed: ${r.status}`);
      return data;
    },
    single: async (file) => {
      const { compressImage } = await import('../utils/imageCompression');
      const formData = new FormData();
      let out = file;
      try { out = await compressImage(file, { maxWidth: 1280, maxHeight: 1280, quality: 0.82 }); } catch {}
      formData.append('image', out);
      const r = await authedFetch('/upload/single', {
        method: 'POST',
        body: formData,
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || `Upload failed: ${r.status}`);
      return data;
    },
    chatAttachment: async (file, { encrypted = false } = {}) => {
      const formData = new FormData();
      formData.append('file', file);
      const qs = encrypted ? '?encrypted=true' : '';
      return authedFetch(`/upload/attachment${qs}`, {
        method: 'POST',
        body: formData,
      }).then(async (r) => {
        const data = await r.json();
        if (!r.ok) throw new Error(data.error || 'Upload failed');
        return data;
      }).catch((err) => {
        if (err instanceof Error && err.message === 'Failed to fetch') {
          throw new Error('Upload failed - server unreachable');
        }
        throw err;
      });
    },
  },
};

export default api;

