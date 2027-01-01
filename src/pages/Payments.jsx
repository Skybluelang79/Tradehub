import { useState, useEffect, useCallback } from 'react';
import { Header } from '../components/layout';
import { Badge, Button } from '../components/ui';
import Modal from '../components/ui/Modal';
import { GiftCardModal, OrdersPanel, SupportChat } from '../components/features';
import { MeetupPanel, ReturnRequests, SecurityActivity } from '../components/marketplace/MarketplaceExtras';
import { useToast } from '../components/ui/Toast';
import { ShieldIcon, PlusIcon, CheckIcon, ClockIcon, GiftIcon, TrendingUpIcon } from '../components/ui/Icons';
import { useApp } from '../context';
import { useAuth } from '../context/AuthContext';
import { api } from '../services/client';
import { payWithCard } from '../services/paystack';
import { formatPrice, formatDate } from '../utils/helpers';
import '../styles/globals.css';
import './Payments.css';

const STATUS_LABELS = {
  awaiting_payment: 'Awaiting Payment',
  pending: 'In Escrow',
  completed: 'Completed',
  refunded: 'Refunded',
};

const PAYOUT_METHODS = [
  { id: 'bank', name: 'Bank Transfer', fields: ['bank', 'accountName', 'accountNumber'] },
];

function formatCents(cents) {
  return formatPrice((cents || 0) / 100);
}

export default function Payments() {
  const { paymentMethods, removePaymentMethod, setDefaultPaymentMethod, transactions, items, setSelectedItem, setActiveTab } = useApp();
  const { isAuthenticated, user: authUser } = useAuth();
  const { addToast } = useToast();

  const [showAddModal, setShowAddModal] = useState(false);
  const [filter, setFilter] = useState('all');
  const [newCard, setNewCard] = useState({ type: 'visa', last4: '', expiry: '', name: '', isDefault: false });
  const [addingCard, setAddingCard] = useState(false);
  const [showEscrowInfo, setShowEscrowInfo] = useState(false);

  const [wallet, setWallet] = useState(null);
  const [backendTransactions, setBackendTransactions] = useState(null);
  const [backendMethods, setBackendMethods] = useState(null);
  const [paymentOptions, setPaymentOptions] = useState(null);
  const [payouts, setPayouts] = useState([]);
  const [myId, setMyId] = useState(null);

  const [showRedeemModal, setShowRedeemModal] = useState(false);
  const [redeemCode, setRedeemCode] = useState('');
  const [cardPreview, setCardPreview] = useState('');
  const [showGiftCardModal, setShowGiftCardModal] = useState(false);

  const [showPayoutModal, setShowPayoutModal] = useState(false);
  const [payoutAmount, setPayoutAmount] = useState('');
  const [payoutMethod, setPayoutMethod] = useState('bank');
  const [payoutFields, setPayoutFields] = useState({});
  const [payoutBusy, setPayoutBusy] = useState(false);
  const [payoutCode, setPayoutCode] = useState('');
  const [payoutError, setPayoutError] = useState('');
  const [payoutKycVerified, setPayoutKycVerified] = useState(null);
  const [payoutTwoFactorEnabled, setPayoutTwoFactorEnabled] = useState(null);
  const [banks, setBanks] = useState([]);
  const [banksLoading, setBanksLoading] = useState(false);
  const [bankDropdownOpen, setBankDropdownOpen] = useState(false);
  const [bankSearch, setBankSearch] = useState('');

  const [disputeTxn, setDisputeTxn] = useState(null);
  const [disputeReason, setDisputeReason] = useState('');
  const [disputeDetails, setDisputeDetails] = useState('');
  const [disputeBusy, setDisputeBusy] = useState(false);

  const [disputes, setDisputes] = useState([]);
  const [activeDispute, setActiveDispute] = useState(null);
  const [activeDisputeLoading, setActiveDisputeLoading] = useState(false);
  const [evidenceText, setEvidenceText] = useState('');
  const [evidenceUrl, setEvidenceUrl] = useState('');
  const [evidenceBusy, setEvidenceBusy] = useState(false);

  const refresh = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const [me, w, t, m, o, p, d] = await Promise.all([
        api.auth.me(),
        api.payments.wallet(),
        api.payments.transactions('all'),
        api.payments.methods(),
        api.payments.options().catch(() => ({ methods: [] })),
        api.payouts.list(),
        api.disputes.list().catch(() => ({ disputes: [] })),
      ]);
      setMyId(me.user?.id || authUser?.id);
      setWallet(w.wallet);
      setBackendTransactions(t.transactions);
      setBackendMethods(m.methods);
      setPaymentOptions(o);
      setPayouts(p.payouts);
      setDisputes(d.disputes || []);
    } catch (err) {
      if (err.message !== 'Failed to fetch') {
        addToast(err.message || 'Could not load payment data', 'error');
      }
    }
  }, [isAuthenticated, authUser?.id, addToast]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    if (showPayoutModal) {
      setPayoutError('');
      setPayoutCode('');
      api.verification.status()
        .then((res) => setPayoutKycVerified(Boolean(res.identityVerified || res.kyc?.status === 'verified')))
        .catch(() => setPayoutKycVerified(null));
      api.auth.twoFactorStatus()
        .then((res) => setPayoutTwoFactorEnabled(Boolean(res.enabled)))
        .catch(() => setPayoutTwoFactorEnabled(null));
      setBanksLoading(true);
      api.payouts.banks('africa')
        .then((res) => setBanks(res.banks || []))
        .catch((err) => {
          console.error('Failed to load banks:', err);
          addToast('Could not load banks', 'error');
        })
        .finally(() => setBanksLoading(false));
    }
  }, [showPayoutModal, addToast]);

  const activeMethods = backendMethods ?? paymentMethods;
  const activeTransactions = backendTransactions ?? transactions;
  const paymentGuide = [
    { id: 'card', title: 'Cards', text: 'Pay instantly with Visa, Mastercard or Verve. International cards may include a processing surcharge.' },
    { id: 'bank_transfer', title: 'Bank transfer', text: 'Get a dedicated account number for this order and pay from any bank app.' },
    { id: 'mobile_money', title: 'Mobile money', text: 'Pay from MTN, Airtel or another supported mobile money wallet.' },
    { id: 'gift_card', title: 'Gift cards & store credit', text: 'Apply a gift card or your TradeHub credit at checkout.' },
  ].filter((item) => {
    if (item.id === 'card') return true;
    return (paymentOptions?.methods || []).some((m) => m.id === item.id && m.enabled !== false);
  });

  const handleAddCard = async () => {
    if (!newCard.name.trim()) {
      addToast('Enter the name on the card', 'error');
      return;
    }
    setAddingCard(true);
    try {
      const init = await api.payments.tokenizeCard();
      try {
        await payWithCard({
          publicKey: init.publicKey,
          email: init.email,
          amountCents: init.amountMinor,
          currency: init.currency,
          reference: init.reference,
          accessCode: init.accessCode,
          channels: ['card'],
          onSuccess: async () => {
            try {
              await api.payments.verifyTokenize(init.reference, { isDefault: newCard.isDefault });
              addToast('Card added — ready for quicker checkout', 'success');
              refresh();
              setNewCard({ type: 'visa', last4: '', expiry: '', name: '', isDefault: false });
              setShowAddModal(false);
            } catch (err) {
              addToast(err.message || 'Could not save your card', 'error');
            }
          },
          onClose: () => {
            addToast('Card not saved — popup closed before the card was verified', 'info');
          },
        });
      } catch (err) {
        addToast(err.message || 'Could not open Paystack. Check your connection.', 'error');
      }
    } catch (err) {
      if (err.message === 'Failed to fetch') {
        addToast('Cannot save cards while offline', 'error');
      } else {
        addToast(err.message || 'Could not start card verification', 'error');
      }
    } finally {
      setAddingCard(false);
    }
  };

  const handleRemoveCard = async (methodId) => {
    try {
      await api.payments.removeMethod(methodId);
      refresh();
    } catch (err) {
      removePaymentMethod(methodId);
    }
  };

  const handleSetDefault = async (methodId) => {
    try {
      await api.payments.setDefault(methodId);
      refresh();
    } catch (err) {
      setDefaultPaymentMethod(methodId);
    }
  };

  const handleConfirmReceipt = async (txnId) => {
    try {
      await api.payments.confirmReceipt(txnId);
      addToast('Delivery confirmed — funds released. You can now review the seller.', 'success');
      refresh();
    } catch (err) {
      addToast(err.message || 'Could not confirm delivery', 'error');
    }
  };

  const openItemForReview = (itemId) => {
    const item = items.find((i) => i.id === itemId);
    if (!item) {
      addToast('This listing is no longer available', 'info');
      return;
    }
    setSelectedItem(item);
    setActiveTab('home');
  };

  const handleRequestRefund = async (txn) => {
    try {
      await api.payments.refund(txn.id);
      addToast('Refund requested. Funds returned to your balance.', 'success');
      refresh();
    } catch (err) {
      addToast(err.message || 'Could not refund payment', 'error');
    }
  };

  const openDispute = (txn) => {
    setDisputeTxn(txn);
    setDisputeReason('');
    setDisputeDetails('');
  };

  const handleOpenDispute = async () => {
    if (!disputeTxn || !disputeReason) {
      addToast('Please choose a reason for the dispute', 'error');
      return;
    }
    setDisputeBusy(true);
    try {
      const res = await api.disputes.open({ transactionId: disputeTxn.id, reason: disputeReason, description: disputeDetails });
      const hours = res.evidenceWindowHours || 72;
      addToast(`Dispute opened. Add your evidence within ${hours} hours.`, 'success');
      setDisputeTxn(null);
      refresh();
    } catch (err) {
      addToast(err.message || 'Could not open dispute', 'error');
    } finally {
      setDisputeBusy(false);
    }
  };

  const openDisputeView = async (txn) => {
    const match = disputes.find((d) => d.transaction_id === txn.id);
    if (!match) {
      addToast('Could not find the dispute for this transaction', 'error');
      return;
    }
    setActiveDisputeLoading(true);
    setEvidenceText('');
    setEvidenceUrl('');
    try {
      const detail = await api.disputes.get(match.id);
      setActiveDispute(detail);
    } catch (err) {
      addToast(err.message || 'Could not load the dispute', 'error');
    } finally {
      setActiveDisputeLoading(false);
    }
  };

  const reloadActiveDispute = async () => {
    if (!activeDispute?.dispute?.id) return;
    const detail = await api.disputes.get(activeDispute.dispute.id);
    setActiveDispute(detail);
    refresh();
  };

  const handleEvidenceFile = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setEvidenceBusy(true);
    try {
      const res = await api.upload.single(file);
      const url = res?.file?.url || res?.url;
      if (!url) throw new Error('Upload failed');
      setEvidenceUrl(url);
      addToast('Evidence attached', 'success');
    } catch (err) {
      addToast(err.message || 'Could not upload evidence', 'error');
    } finally {
      setEvidenceBusy(false);
      e.target.value = '';
    }
  };

  const handleSubmitEvidence = async () => {
    if (!activeDispute?.dispute?.id) return;
    if (!evidenceText.trim() && !evidenceUrl) {
      addToast('Describe the evidence or attach a file', 'error');
      return;
    }
    setEvidenceBusy(true);
    try {
      await api.disputes.evidence(activeDispute.dispute.id, {
        type: evidenceUrl ? 'image' : 'text',
        content: evidenceText.trim(),
        url: evidenceUrl,
      });
      setEvidenceText('');
      setEvidenceUrl('');
      await reloadActiveDispute();
      addToast('Evidence submitted', 'success');
    } catch (err) {
      addToast(err.message || 'Could not submit evidence', 'error');
    } finally {
      setEvidenceBusy(false);
    }
  };

  const DISPUTE_REASONS = [
    'Item not as described',
    'Item not received',
    'Item damaged or defective',
    'Seller not responding',
    'Payment issue',
    'Other',
  ];

  const handleRedeem = async () => {
    if (!redeemCode.trim()) {
      addToast('Enter a gift card code', 'error');
      return;
    }
    try {
      const res = await api.payments.redeemGiftCard(redeemCode.trim());
      addToast(`Gift card redeemed! Added ${formatCents(res.balanceCents)} credit`, 'success');
      setRedeemCode('');
      setCardPreview('');
      setShowRedeemModal(false);
      refresh();
    } catch (err) {
      addToast(err.message || 'Could not redeem gift card', 'error');
    }
  };

  const browseCardImage = (file) => {
    if (!file) return;
    if (!file.type.startsWith('image/')) {
      addToast('Please choose an image file', 'error');
      return;
    }
    const reader = new FileReader();
    reader.onload = () => setCardPreview(reader.result);
    reader.readAsDataURL(file);
  };

  const handleRequestPayout = async () => {
    const amountCents = Math.round(parseFloat(payoutAmount || '0') * 100);
    if (!amountCents || amountCents < 100) {
      addToast('Enter an amount of at least $1.00', 'error');
      return;
    }
    const method = PAYOUT_METHODS.find((m) => m.id === payoutMethod);
    const details = { ...payoutFields };
    // Handle bank selection
    if (payoutMethod === 'bank' && details.bank) {
      const selectedBank = banks.find(b => b.code === details.bank || b.name === details.bank);
      if (selectedBank) {
        details.bankCode = selectedBank.code;
        details.bankName = selectedBank.name;
        details.bank = selectedBank.name;
      }
    }
    const missing = method.fields.some((f) => {
      if (f === 'bank') return !details.bank && !details.bankCode;
      return !details[f]?.trim();
    });
    if (missing) {
      addToast('Please fill in all payout details', 'error');
      return;
    }
    if (wallet && amountCents > wallet.available_cents) {
      addToast('Amount exceeds available balance', 'error');
      return;
    }
    setPayoutBusy(true);
    setPayoutError('');
    try {
      await api.payouts.request({
        amountCents,
        method: payoutMethod,
        details,
        twoFactorCode: payoutCode.trim() || undefined,
      });
      addToast('Payout requested!', 'success');
      setShowPayoutModal(false);
      setPayoutAmount('');
      setPayoutFields({});
      setPayoutCode('');
      refresh();
    } catch (err) {
      if (err.code === 'kyc_required') {
        setPayoutKycVerified(false);
        setPayoutError('Verify your identity before requesting a payout.');
      } else if (err.code === '2fa_required') {
        setPayoutTwoFactorEnabled(true);
        setPayoutError('Enter your two-factor authentication code to continue.');
      } else if (err.code === 'invalid_2fa') {
        setPayoutError('That authentication code is invalid. Try the next code from your app.');
      } else {
        setPayoutError(err.message || 'Could not request payout');
      }
      addToast(err.message || 'Could not request payout', 'error');
    } finally {
      setPayoutBusy(false);
    }
  };

  const handleCancelPayout = async (id) => {
    try {
      await api.payouts.cancel(id);
      addToast('Payout cancelled', 'success');
      refresh();
    } catch (err) {
      addToast(err.message || 'Could not cancel payout', 'error');
    }
  };

  const filteredTransactions = activeTransactions.filter((t) => {
    if (filter === 'all') return true;
    if (filter === 'pending') return t.status === 'pending';
    const type = t.buyer_id !== undefined && myId ? (t.seller_id === myId ? 'received' : 'sent') : t.type;
    return type === filter;
  });

  return (
    <div className="page">
      <Header title="Payments" subtitle="Manage your payments, wallet and payouts" />

      <div className="payments-content">
        <section className="payments-section">
          <div className="buyer-protection-card" onClick={() => setShowEscrowInfo(true)} style={{ cursor: 'pointer' }}>
            <div className="protection-icon"><ShieldIcon size={24} /></div>
            <div className="protection-content">
              <h3 className="protection-title">Buyer Protection</h3>
              <p className="protection-text">All payments are secured with escrow. Your money is held safely until you confirm receipt of the item.</p>
              <span className="protection-learn">Tap to learn more →</span>
            </div>
          </div>

          {wallet && (
            <>
              <div className="pay-hero">
                <div className="pay-hero-glow" aria-hidden="true" />
                <div className="pay-hero-top">
                  <div>
                    <span className="pay-hero-label">Total Balance</span>
                    <div className="pay-hero-balance">{formatCents(wallet.available_cents + wallet.credit_cents)}</div>
                    <span className="pay-hero-sub">Store credit + available earnings</span>
                  </div>
                  <span className="pay-hero-shield" title="Escrow protected">
                    <ShieldIcon size={22} />
                  </span>
                </div>
                <div className="pay-hero-actions">
                  <button className="pay-hero-btn" onClick={() => setShowRedeemModal(true)}>
                    <GiftIcon size={16} />
                    Redeem Gift Card
                  </button>
                  <button className="pay-hero-btn" onClick={() => window.dispatchEvent(new CustomEvent('openGiftMall'))}>
                    <GiftIcon size={16} />
                    Gift Mall
                  </button>
                  <button className="pay-hero-btn" onClick={() => setShowPayoutModal(true)} disabled={wallet.available_cents < 100}>
                    <TrendingUpIcon size={16} />
                    Payout
                  </button>
                </div>
              </div>
              <div className="wallet-grid">
                <div className="wallet-cell">
                  <span className="wallet-label">Store Credit</span>
                  <span className="wallet-value accent">{formatCents(wallet.credit_cents)}</span>
                </div>
                <div className="wallet-cell">
                  <span className="wallet-label">Available Balance</span>
                  <span className="wallet-value">{formatCents(wallet.available_cents)}</span>
                </div>
                <div className="wallet-cell">
                  <span className="wallet-label">Pending Payout</span>
                  <span className="wallet-value">{formatCents(wallet.pending_cents)}</span>
                </div>
                <div className="wallet-cell">
                  <span className="wallet-label">Lifetime Earnings</span>
                  <span className="wallet-value">{formatCents(wallet.lifetime_cents)}</span>
                </div>
              </div>
            </>
          )}
        </section>

        <section className="payments-section">
          <div className="section-header">
            <h2 className="section-title">How to Pay</h2>
            <span className="section-subtitle">Cards, local rails and store credit</span>
          </div>
          <div className="payment-guide-grid">
            {paymentGuide.map((item) => (
              <button key={item.id} className="payment-guide-card" onClick={() => setActiveTab('home')}>
                <span className="payment-guide-title">{item.title}</span>
                <span className="payment-guide-text">{item.text}</span>
                <span className="payment-guide-link">Browse items →</span>
              </button>
            ))}
          </div>
        </section>

        <section className="payments-section">
          <div className="section-header">
            <h2 className="section-title">Orders</h2>
            <span className="section-subtitle">Purchases, shipping and handoffs</span>
          </div>
          <OrdersPanel />
        </section>

        <div className="payments-layout">
        <div className="payments-col">
      <div className="section">
        <div className="section-header">
          <h2 className="section-title">Payment Methods</h2>
          <span className="section-subtitle">Cards &amp; wallets</span>
        </div>

        {activeMethods.length === 0 && (
          <div className="empty-state" style={{ padding: '20px' }}>
            <p className="empty-text" style={{ marginBottom: 12 }}>No payment methods added yet. Add a card to check out faster.</p>
          </div>
        )}

        {activeMethods.map((method) => (
          <div key={method.id} className="payment-card-item">
            <div className={`card-brand-icon ${method.brand || method.type}`}>{(method.brand || method.type).toUpperCase()}</div>
            <div className="card-details">
              <div className="card-number">•••• •••• •••• {method.last4}</div>
              <div className="card-expiry">Expires {method.exp_month}/{method.exp_year}</div>
            </div>
            {method.is_default && <span className="default-tag">Default</span>}
            <div className="card-actions">
              {!method.is_default && <button className="card-action-btn" onClick={() => handleSetDefault(method.id)}>Set Default</button>}
              <button className="card-action-btn danger" onClick={() => handleRemoveCard(method.id)}>Remove</button>
            </div>
          </div>
        ))}

        <button className="add-card-btn" onClick={() => setShowAddModal(true)}>
          <PlusIcon size={20} />
          Add New Card
        </button>
        <p className="pay-trust-note">
          <ShieldIcon size={12} />
          Your card details are stored securely and never shared with sellers.
        </p>
      </div>
        </div>

        <div className="payments-col payments-col-stack">
          <div className="section">
            <div className="section-header">
              <h2 className="section-title">Gift Cards &amp; Store Credit</h2>
              <button className="wallet-redeem-btn" onClick={() => setShowRedeemModal(true)}>Redeem</button>
            </div>
            <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginBottom: 12 }}>
              Redeem a TradeHub gift card to add store credit, or buy one from $20, $50, $100, $500 or $1,000.
            </p>
            <div className="gc-actions">
              <button className="wallet-redeem-btn wallet-browse-btn" onClick={() => window.dispatchEvent(new CustomEvent('openGiftMall'))}>
                <GiftIcon size={16} />
                Browse Gift Mall
              </button>
              <button className="wallet-redeem-btn wallet-browse-btn" onClick={() => setShowGiftCardModal(true)}>
                View sample designs
              </button>
            </div>
          </div>
        </div>
        </div>

        <section className="payments-section">
          <div className="section-header">
            <h2 className="section-title">Payouts</h2>
            <span className="section-subtitle">Move earnings to your bank</span>
          </div>
          {payouts.length === 0 ? (
            <div className="empty-state" style={{ padding: '20px' }}>
              <p className="empty-text" style={{ marginBottom: 12 }}>Earn from sales, then request a payout to your bank account.</p>
              <Button onClick={() => setShowPayoutModal(true)}>Request Payout</Button>
            </div>
          ) : (
            <>
              {payouts.map((p) => (
                <div key={p.id} className="transaction-item">
                  <div className="transaction-icon">
                    {p.status === 'pending' ? <ClockIcon size={20} /> : <CheckIcon size={20} />}
                  </div>
                  <div className="transaction-info">
                    <div className="transaction-title">Payout · {p.method}</div>
                    <div className="transaction-date">{formatDate(p.created_at)}</div>
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginTop: 4 }}>
                      <span className={`transaction-status ${p.status}`}>{STATUS_LABELS[p.status] || p.status}</span>
                    </div>
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 8 }}>
                    <div className="transaction-amount">{formatCents(p.amount_cents)}</div>
                    {p.status === 'pending' && (
                      <button className="card-action-btn danger" onClick={() => handleCancelPayout(p.id)}>Cancel</button>
                    )}
                  </div>
                </div>
              ))}
              <div style={{ marginTop: 12 }}>
                <Button block onClick={() => setShowPayoutModal(true)} disabled={!wallet || wallet.available_cents < 100}>
                  {wallet && wallet.available_cents < 100 ? 'No available balance to withdraw' : 'Request Payout'}
                </Button>
              </div>
            </>
          )}
        </section>

        <section className="payments-section">
        <div className="section-header">
          <h2 className="section-title">Transaction History</h2>
        </div>

        <div className="filter-tabs">
          {['all', 'received', 'sent', 'pending'].map((f) => (
            <button key={f} className={`filter-tab ${filter === f ? 'active' : ''}`} onClick={() => setFilter(f)}>
              {f.charAt(0).toUpperCase() + f.slice(1)}
            </button>
          ))}
        </div>

        {filteredTransactions.length === 0 ? (
          <div className="empty-state" style={{ padding: '40px 20px' }}>
            <div className="empty-icon">
              <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
                <rect x="1" y="4" width="22" height="16" rx="2" ry="2" />
                <line x1="1" y1="10" x2="23" y2="10" />
              </svg>
            </div>
            <h3 className="empty-title">No transactions</h3>
            <p className="empty-text">Your transaction history will appear here</p>
          </div>
        ) : (
          filteredTransactions.map((txn) => {
            const isReceived = myId ? txn.seller_id === myId : txn.type === 'received';
            const status = txn.status === 'awaiting_payment' ? 'awaiting_payment' : txn.status;
            return (
              <div key={txn.id} className="transaction-item">
                <div className="transaction-icon">
                  {status === 'pending' ? (
                    <ClockIcon size={20} />
                  ) : (
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
                      <circle cx="8.5" cy="8.5" r="1.5" />
                      <polyline points="21 15 16 10 5 21" />
                    </svg>
                  )}
                </div>
                <div className="transaction-info">
                  <div className="transaction-title">{txn.item_title || txn.itemTitle}</div>
                  <div className="transaction-date">{formatDate(txn.created_at || txn.createdAt)}</div>
                  <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginTop: 4 }}>
                    {status === 'awaiting_payment' && (
                      <span className="transaction-status awaiting_payment">Awaiting Payment</span>
                    )}
                    {status === 'pending' && (
                      <>
                        <span className="transaction-status pending">Escrow</span>
                        <Badge variant="warning" style={{ fontSize: 10 }}>Awaiting Confirmation</Badge>
                      </>
                    )}
                    {status === 'completed' && (
                      <span className="transaction-status completed">Completed</span>
                    )}
                     {status === 'refunded' && (
                       <span className="transaction-status refunded">Refunded</span>
                     )}
                     {status === 'disputed' && (
                       <span className="transaction-status disputed">Disputed</span>
                     )}
                     {(status === 'pending' || status === 'completed') && (
                       <span className="protection-chip">
                         <ShieldIcon size={11} />
                         Protected
                       </span>
                     )}
                   </div>
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 8 }}>
                  <div className={`transaction-amount ${isReceived ? 'received' : 'sent'}`}>
                    {isReceived ? '+' : '-'}{formatPrice(txn.amount)}
                  </div>
                  {status === 'pending' && isReceived && (
                    <span className="escrow-badge">
                      <ShieldIcon size={12} />
                      Awaiting Buyer
                    </span>
                  )}
                  {status === 'pending' && !isReceived && (
                    <>
                      <span className="escrow-badge">
                        <ShieldIcon size={12} />
                        In Escrow
                      </span>
                      <button className="release-btn" onClick={() => handleConfirmReceipt(txn.id)}>
                        <CheckIcon size={14} />
                        Confirm Delivery
                      </button>
                      <div style={{ display: 'flex', gap: 6 }}>
                        <button className="dispute-btn" onClick={() => openDispute(txn)}>
                          Dispute
                        </button>
                        <button className="dispute-btn refund" onClick={() => handleRequestRefund(txn)}>
                          Refund
                        </button>
                      </div>
                    </>
                  )}
                  {status === 'completed' && !isReceived && (
                    <button className="dispute-btn" onClick={() => openItemForReview(txn.item_id)}>
                      Leave a Review
                    </button>
                  )}
                  {status === 'awaiting_payment' && !isReceived && (
                    <button className="dispute-btn" onClick={() => openDispute(txn)}>
                      Dispute
                    </button>
                  )}
                  {status === 'disputed' && (
                    <>
                      <span className="escrow-badge">
                        <ShieldIcon size={12} />
                        Under Review
                      </span>
                      <button className="dispute-btn" onClick={() => openDisputeView(txn)}>
                        View Dispute
                      </button>
                    </>
                  )}
                  {status !== 'disputed' && disputes.some((d) => d.transaction_id === txn.id) && (
                    <button className="dispute-btn" onClick={() => openDisputeView(txn)}>
                      View Dispute
                    </button>
                  )}
                </div>
              </div>
            );
          })
        )}
        </section>

        <section className="payments-section">
          <div className="section-header">
            <h2 className="section-title">Get Help</h2>
            <span className="section-subtitle">Payment support and quick answers</span>
          </div>
          <SupportChat variant="inline" context="payments" />
        </section>

        <section className="payments-section">
          <div className="section-header">
            <h2 className="section-title">Delivery &amp; Safety</h2>
            <span className="section-subtitle">Meetups, returns and account activity</span>
          </div>
          {activeTransactions
            .filter((txn) => ['pending', 'completed'].includes(txn.status || txn.state))
            .slice(0, 3)
            .map((txn) => (
              <MeetupPanel key={txn.id} txnId={txn.id} itemId={txn.item_id || txn.itemId} />
            ))}

          <ReturnRequests transactions={activeTransactions} />

          <SecurityActivity />
        </section>
      </div>

      <Modal isOpen={showEscrowInfo} onClose={() => setShowEscrowInfo(false)} title="How Escrow Works">
        <div className="escrow-info-list">
          <div className="escrow-step">
            <div className="escrow-step-num">1</div>
            <div>
              <strong>Buyer sends payment</strong>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginTop: 2 }}>Funds are held securely in escrow</p>
            </div>
          </div>
          <div className="escrow-step">
            <div className="escrow-step-num">2</div>
            <div>
              <strong>Seller ships/delivers item</strong>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginTop: 2 }}>Seller sends the item or meets in person</p>
            </div>
          </div>
          <div className="escrow-step">
            <div className="escrow-step-num">3</div>
            <div>
              <strong>Buyer confirms receipt</strong>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginTop: 2 }}>Buyer inspects item and confirms it's as described</p>
            </div>
          </div>
          <div className="escrow-step">
            <div className="escrow-step-num">4</div>
            <div>
              <strong>Payment released to seller</strong>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginTop: 2 }}>Funds are transferred to the seller</p>
            </div>
          </div>
          <div className="escrow-protection-note">
            <ShieldIcon size={16} />
            <span>Your payment is protected in escrow. It is released when you confirm delivery or automatically after 7 days. Open a dispute before release if the item is not as described.</span>
          </div>
        </div>
      </Modal>

      <Modal isOpen={showAddModal} onClose={() => setShowAddModal(false)} title="Add Card"
        footer={<Button block onClick={handleAddCard} disabled={addingCard || !newCard.name}>{addingCard ? 'Saving…' : 'Verify & Add Card'}</Button>}>
        <div className="modal-form">
          <div className="input-group">
            <label className="input-label">Card Type</label>
            <div className="card-type-selector">
              {['visa', 'mastercard', 'amex'].map((type) => (
                <div key={type} className={`card-type-option ${newCard.type === type ? 'active' : ''}`} onClick={() => setNewCard({ ...newCard, type })}>
                  <div className={`card-brand-icon ${type}`} style={{ width: 40, height: 28 }}>{type.toUpperCase().slice(0, 4)}</div>
                  <span>{type.charAt(0).toUpperCase() + type.slice(1)}</span>
                </div>
              ))}
            </div>
          </div>
          <div className="input-group">
            <label className="input-label">Cardholder Name</label>
            <input type="text" className="input" placeholder="Name on card" value={newCard.name} onChange={(e) => setNewCard({ ...newCard, name: e.target.value })} />
          </div>
          <div className="input-group">
            <p style={{ color: 'var(--text-secondary)', fontSize: 13, lineHeight: 1.5 }}>
              We'll open Paystack's secure popup to enter and verify your card, just like a real Paystack payment.
              A small refundable charge is placed and returned immediately, then your card is saved for one-tap checkout.
            </p>
          </div>
          <label className="checkbox-label">
            <input type="checkbox" checked={newCard.isDefault} onChange={(e) => setNewCard({ ...newCard, isDefault: e.target.checked })} />
            Set as default payment method
          </label>
        </div>
      </Modal>

      <Modal isOpen={showRedeemModal} onClose={() => { setShowRedeemModal(false); setRedeemCode(''); }} title="Redeem Gift Card"
        footer={<Button block onClick={handleRedeem} disabled={!redeemCode.trim()}>Redeem</Button>}>
        <div className="modal-form">
          <div className="input-group">
            <label className="input-label">Gift Card Code</label>
            <input type="text" className="input" placeholder="XXXX-XXXX-XXXX" value={redeemCode} onChange={(e) => setRedeemCode(e.target.value.toUpperCase())} />
          </div>
          <div className="input-group">
            <label className="input-label">Browse your card from your folder</label>
            <label className={`gc-browse-card ${cardPreview ? 'has-preview' : ''}`}>
              {cardPreview ? (
                <img src={cardPreview} alt="Your gift card" />
              ) : (
                <span className="gc-browse-card-placeholder">Browse… pick the card image to double-check the code</span>
              )}
              <input
                type="file"
                accept="image/*"
                style={{ display: 'none' }}
                onChange={(e) => browseCardImage(e.target.files?.[0])}
              />
            </label>
          </div>
          <p style={{ color: 'var(--text-secondary)', fontSize: 13 }}>
            The balance will be added to your store credit and can be used at checkout.
          </p>
          <button type="button" className="wallet-redeem-btn wallet-browse-btn" onClick={() => setShowGiftCardModal(true)}>
            Not sure where the code is? View sample designs
          </button>
        </div>
      </Modal>

      <GiftCardModal
        isOpen={showGiftCardModal}
        onClose={() => setShowGiftCardModal(false)}
        onPurchased={refresh}
      />

      <Modal isOpen={showPayoutModal} onClose={() => { setShowPayoutModal(false); setPayoutFields({}); }} title="Request Payout"
        footer={
          <Button block onClick={handleRequestPayout} disabled={payoutBusy || payoutKycVerified === false || (payoutTwoFactorEnabled && !payoutCode.trim())}>
            {payoutBusy ? 'Requesting...' : 'Request Payout'}
          </Button>
        }>
        <div className="modal-form">
          {payoutError && (
            <p style={{ color: 'var(--error)', fontSize: 13, marginBottom: 12 }}>{payoutError}</p>
          )}
          {payoutKycVerified === false && (
            <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 10, padding: 12, marginBottom: 14 }}>
              <div style={{ fontWeight: 600, marginBottom: 4 }}>Identity verification required</div>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginBottom: 10 }}>
                Payouts are only available after your identity is verified. This protects buyers and sellers from fraud.
              </p>
              <Button block onClick={() => { setShowPayoutModal(false); setActiveTab('profile'); }}>
                Verify my identity
              </Button>
            </div>
          )}
          {payoutTwoFactorEnabled && (
            <div className="input-group">
              <label className="input-label">Two-factor authentication code</label>
              <input
                type="text"
                className="input"
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={20}
                placeholder="6-digit code or backup code"
                value={payoutCode}
                onChange={(e) => { setPayoutCode(e.target.value); if (payoutError) setPayoutError(''); }}
              />
            </div>
          )}
          <div className="input-group">
            <label className="input-label">Amount (₦)</label>
            <input
              type="number"
              className="input"
              min="1"
              placeholder="e.g. 25.00"
              value={payoutAmount}
              onChange={(e) => setPayoutAmount(e.target.value)}
            />
            {wallet && <p style={{ color: 'var(--text-secondary)', fontSize: 12, marginTop: 6 }}>Available: {formatCents(wallet.available_cents)}</p>}
          </div>
          {PAYOUT_METHODS.length > 1 && (
            <div className="input-group">
              <label className="input-label">Method</label>
              <div className="card-type-selector">
                {PAYOUT_METHODS.map((m) => (
                  <div key={m.id} className={`card-type-option ${payoutMethod === m.id ? 'active' : ''}`} onClick={() => { setPayoutMethod(m.id); setPayoutFields({}); }}>
                    <span>{m.name}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
          {PAYOUT_METHODS.find((m) => m.id === payoutMethod).fields.map((f) => (
            <div className="input-group" key={f}>
              <label className="input-label">
                {f === 'accountName' ? 'Account Name' :
                  f === 'accountNumber' ? 'Account Number' :
                  f === 'bank' ? 'Bank' :
                  'Bank'}
              </label>
              {f === 'bank' ? (
                <div className="bank-select">
                  <button
                    type="button"
                    className="input bank-select-trigger"
                    onClick={() => setBankDropdownOpen((v) => !v)}
                    disabled={banksLoading}
                  >
                    {(() => {
                      const selected = banks.find((b) => (b.code || b.name) === payoutFields[f]);
                      return (
                        <span className="bank-select-value">
                          <span>{selected ? `${selected.name}${selected._country ? ` (${selected._country})` : ''}` : (banksLoading ? 'Loading banks...' : 'Select your bank')}</span>
                        </span>
                      );
                    })()}
                    <span className="bank-select-caret">▾</span>
                  </button>
                  {bankDropdownOpen && (
                    <>
                      <div className="bank-select-backdrop" onClick={() => setBankDropdownOpen(false)} />
                      <div className="bank-select-menu">
                        <input
                          type="text"
                          className="input bank-select-search"
                          placeholder="Search banks…"
                          value={bankSearch}
                          onChange={(e) => setBankSearch(e.target.value)}
                          autoFocus
                        />
                        <div className="bank-select-list">
                          {banks
                            .filter((b) => !bankSearch || b.name?.toLowerCase().includes(bankSearch.toLowerCase()))
                            .map((b) => {
                              const value = b.code || b.name;
                              return (
                                <button
                                  type="button"
                                  key={value}
                                  className={`bank-select-option ${payoutFields[f] === value ? 'active' : ''}`}
                                  onClick={() => {
                                    setPayoutFields({ ...payoutFields, [f]: value });
                                    setBankDropdownOpen(false);
                                    setBankSearch('');
                                  }}
                                >
                                  <span>{b.name}{b._country ? ` (${b._country})` : ''}</span>
                                </button>
                              );
                            })}
                          {!banks.length && <p className="bank-select-empty">{banksLoading ? 'Loading banks...' : 'No banks found'}</p>}
                        </div>
                      </div>
                    </>
                  )}
                </div>
              ) : (
                <input
                  type="text"
                  className="input"
                  value={payoutFields[f] || ''}
                  onChange={(e) => setPayoutFields({ ...payoutFields, [f]: e.target.value })}
                />
              )}
            </div>
          ))}
        </div>
      </Modal>

      <Modal isOpen={!!disputeTxn} onClose={() => setDisputeTxn(null)} title="Open a Dispute"
        footer={
          <Button block onClick={handleOpenDispute} disabled={disputeBusy || !disputeReason}>
            {disputeBusy ? 'Opening...' : 'Submit Dispute'}
          </Button>
        }>
        <div className="modal-form">
          {disputeTxn && (
            <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginBottom: 12 }}>
              {disputeTxn.item_title} · {formatPrice(disputeTxn.amount)}
            </p>
          )}
          <div className="input-group">
            <label className="input-label">Reason</label>
            <select className="input" value={disputeReason} onChange={(e) => setDisputeReason(e.target.value)}>
              <option value="">Select a reason…</option>
              {DISPUTE_REASONS.map((r) => <option key={r} value={r}>{r}</option>)}
            </select>
          </div>
          <div className="input-group">
            <label className="input-label">Describe the issue (optional)</label>
            <textarea
              className="input"
              rows="3"
              placeholder="Tell the mediator what happened…"
              value={disputeDetails}
              onChange={(e) => setDisputeDetails(e.target.value)}
            />
          </div>
          <p style={{ color: 'var(--text-secondary)', fontSize: 12 }}>
            <ShieldIcon size={12} /> Funds stay in escrow until the dispute is resolved. Our team reviews within 24 hours.
          </p>
        </div>
      </Modal>

      <Modal
        isOpen={!!activeDispute || activeDisputeLoading}
        onClose={() => { setActiveDispute(null); setEvidenceText(''); setEvidenceUrl(''); }}
        title="Dispute Details"
      >
        {activeDisputeLoading ? (
          <p style={{ color: 'var(--text-secondary)', fontSize: 13 }}>Loading dispute…</p>
        ) : activeDispute && (
          <div className="modal-form">
            <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 10, padding: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
                <strong>{activeDispute.dispute.item_title}</strong>
                <span className={`transaction-status ${activeDispute.dispute.status === 'open' ? 'pending' : 'completed'}`}>
                  {activeDispute.dispute.status === 'open' ? 'Open' : 'Resolved'}
                </span>
              </div>
              <p style={{ color: 'var(--text-secondary)', fontSize: 13, marginTop: 6 }}>
                {activeDispute.dispute.reason}
              </p>
              {activeDispute.dispute.description && (
                <p style={{ fontSize: 13, marginTop: 6 }}>{activeDispute.dispute.description}</p>
              )}
              {activeDispute.dispute.resolution && (
                <p style={{ fontSize: 13, marginTop: 8 }}>
                  <strong>Ruling:</strong> {activeDispute.dispute.resolution}
                </p>
              )}
              {activeDispute.dispute.status === 'open' && activeDispute.dispute.evidence_deadline && (
                <p style={{ color: 'var(--text-secondary)', fontSize: 12, marginTop: 8 }}>
                  <ClockIcon size={12} />
                  {' '}Evidence window {activeDispute.evidenceWindowOpen ? 'closes' : 'closed'}{' '}
                  {new Date(String(activeDispute.dispute.evidence_deadline).replace(' ', 'T') + 'Z').toLocaleString()}
                </p>
              )}
            </div>

            <div>
              <div className="input-label" style={{ marginBottom: 6 }}>Evidence ({activeDispute.evidence?.length || 0})</div>
              {activeDispute.evidence?.length ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  {activeDispute.evidence.map((item) => (
                    <div key={item.id} style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 10, padding: 10 }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: 12, color: 'var(--text-secondary)' }}>
                        <strong style={{ color: 'var(--text-primary)' }}>{item.user_name || 'User'}</strong>
                        <span>{item.created_at ? new Date(String(item.created_at).replace(' ', 'T') + 'Z').toLocaleString() : ''}</span>
                      </div>
                      {item.content && <p style={{ fontSize: 13, marginTop: 6 }}>{item.content}</p>}
                      {item.url && (
                        <a href={item.url} target="_blank" rel="noreferrer" style={{ fontSize: 13, marginTop: 6, display: 'inline-block' }}>
                          {item.filename || 'Open attachment'}
                        </a>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <p style={{ color: 'var(--text-secondary)', fontSize: 13 }}>No evidence submitted yet.</p>
              )}
            </div>

            {activeDispute.dispute.status === 'open' && activeDispute.evidenceWindowOpen && (
              <div style={{ borderTop: '1px solid var(--border)', paddingTop: 14 }}>
                <div className="input-label" style={{ marginBottom: 6 }}>Add your evidence</div>
                <div className="input-group">
                  <textarea
                    className="input"
                    rows="3"
                    maxLength={2000}
                    placeholder="Explain what happened and include any tracking or order details…"
                    value={evidenceText}
                    onChange={(e) => setEvidenceText(e.target.value)}
                    disabled={evidenceBusy}
                  />
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <label className="auth-link-btn" style={{ cursor: 'pointer' }}>
                    {evidenceBusy ? 'Working…' : evidenceUrl ? 'Replace image' : 'Attach image'}
                    <input type="file" accept="image/*" hidden onChange={handleEvidenceFile} disabled={evidenceBusy} />
                  </label>
                  {evidenceUrl && (
                    <>
                      <img src={evidenceUrl} alt="Evidence preview" style={{ width: 56, height: 56, objectFit: 'cover', borderRadius: 6 }} />
                      <button type="button" className="auth-link-btn" onClick={() => setEvidenceUrl('')} disabled={evidenceBusy}>Remove</button>
                    </>
                  )}
                  <Button onClick={handleSubmitEvidence} disabled={evidenceBusy}>
                    {evidenceBusy ? 'Submitting…' : 'Submit Evidence'}
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}
      </Modal>
    </div>
  );
}
