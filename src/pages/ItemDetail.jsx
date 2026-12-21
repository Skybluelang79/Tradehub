import { useState, useCallback, useMemo, useEffect, useRef } from 'react';
import { Avatar, Rating, Button, Input, Textarea, Select } from '../components/ui';
import { useToast } from '../components/ui/Toast';
import Modal from '../components/ui/Modal';
import { ImageLightbox, PriceChart, BankTransferPanel, ShippingAddressSelect } from '../components/features';
import { api } from '../services/client';
import { payWithCard } from '../services/paystack';
import { useAuth } from '../context/AuthContext';
import {
  ArrowLeftIcon,
  PinIcon,
  EyeIcon,
  HeartIcon,
  ShareIcon,
  StarIcon,
  MessageIcon,
  ShieldIcon,
  MapPinIcon,
  CardIcon,
  CopyIcon,
  ClockIcon,
  CheckIcon,
  PackageIcon,
  EditIcon,
  TrashIcon,
  ZapIcon,
  TrendingUpIcon,
} from '../components/ui/Icons';
import { AdBanner } from '../components/features';
import { TrustBadge, ListingAttributes, CompsPanel, MeetupPanel } from '../components/marketplace/MarketplaceExtras';
import { useApp } from '../context';
import { categories, conditionOptions } from '../services/api';
import { formatPrice, formatDistance, formatDate, normalizeReview } from '../utils/helpers';
import { getCurrencySymbol, formatMoney } from '../utils/currency.js';
import '../styles/globals.css';
import './ItemDetail.css';

const conditionLabels = {
  new: 'New',
  like_new: 'Like New',
  good: 'Good',
  fair: 'Fair',
};

function isSaleActive(item) {
  if (!item) return false;
  return !!(item.salePrice && item.salePrice > 0 && item.salePrice < item.price
    && !(item.saleEndsAt && new Date(item.saleEndsAt) < new Date()));
}

function effectivePrice(item) {
  if (!item) return '';
  return isSaleActive(item) ? item.salePrice : item.price;
}

function FlagIconSvg({ size = 20 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z" />
      <line x1="4" y1="22" x2="4" y2="15" />
    </svg>
  );
}

export default function ItemDetail() {
  const {
    selectedItem,
    setSelectedItem,
    setActiveTab,
    items,
    getUser,
    addConversation,
    getReviewsForUser,
    getUserRating,
    getDistanceFromUser,
    isFavorite,
    toggleFavorite,
    addToCart,
    incrementItemViews,
    markAsSold,
    updateItem,
    deleteItem,
  } = useApp();

  const { addToast } = useToast();
  const { isAuthenticated, user: authUser } = useAuth();

  const [showReviewModal, setShowReviewModal] = useState(false);
  const [reviewRating, setReviewRating] = useState(5);
  const [reviewText, setReviewText] = useState('');
  const [reviewBusy, setReviewBusy] = useState(false);
  // null until the API answers; the local fixtures are only a fallback for
  // the in-flight window or an offline load.
  const [apiReviews, setApiReviews] = useState(null);
  const [currentImageIndex, setCurrentImageIndex] = useState(0);
  const [touchStart, setTouchStart] = useState(null);
  const [showReportModal, setShowReportModal] = useState(false);
  const [reportCategory, setReportCategory] = useState('');
  const [reportDetails, setReportDetails] = useState('');
  const [showLightbox, setShowLightbox] = useState(false);
  const [showAllReviews, setShowAllReviews] = useState(false);
  const [showCheckout, setShowCheckout] = useState(false);
  const [checkoutMethod, setCheckoutMethod] = useState('card');
  const [internationalCard, setInternationalCard] = useState(false);
  const [availableMethods, setAvailableMethods] = useState(null);
  const [walletCredit, setWalletCredit] = useState(0);
  const [giftCode, setGiftCode] = useState('');
  const [checkoutBusy, setCheckoutBusy] = useState(false);
  const [checkoutBreakdown, setCheckoutBreakdown] = useState(null);
  const [checkoutResult, setCheckoutResult] = useState(null);
  const [checkoutBank, setCheckoutBank] = useState(null);
  const [checkoutError, setCheckoutError] = useState('');
  const [savedMethods, setSavedMethods] = useState([]);
  const [useSavedCard, setUseSavedCard] = useState(false);
  const [shippingAddressId, setShippingAddressId] = useState('');
  const [fulfillmentMethod, setFulfillmentMethod] = useState('shipping');
  const [checkoutOrderId, setCheckoutOrderId] = useState('');
  const [showShareModal, setShowShareModal] = useState(false);
  const [showOfferModal, setShowOfferModal] = useState(false);
  const [offerAmount, setOfferAmount] = useState('');
  const [offerMessage, setOfferMessage] = useState('');
  const [offerBusy, setOfferBusy] = useState(false);

  const [showEditModal, setShowEditModal] = useState(false);
  const [editForm, setEditForm] = useState(null);
  const [editBusy, setEditBusy] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [showBoostModal, setShowBoostModal] = useState(false);
  const [boostDays, setBoostDays] = useState(7);
  const [boostBusy, setBoostBusy] = useState(false);
  const [soldBusy, setSoldBusy] = useState(false);

  const [bidAmount, setBidAmount] = useState('');
  const [bidBusy, setBidBusy] = useState(false);
  const [bids, setBids] = useState(null);
  const [now, setNow] = useState(() => Date.now());
  const auctionRef = useRef(null);

  // The seller card and reviews section show what the API recorded, not the
  // demo fixtures. Rows arrive snake_case and are reshaped to the camelCase
  // shape the rest of the page already renders. The monotonic fetch id keeps
  // a slow response from overwriting a newer seller's reviews.
  const reviewsFetchIdRef = useRef(0);
  const checkoutKeyRef = useRef(null);
  const fetchSellerReviews = useCallback(() => {
    const sellerId = selectedItem?.sellerId;
    if (!sellerId) return Promise.resolve();
    const fetchId = ++reviewsFetchIdRef.current;
    return api.reviews.forUser(sellerId)
      .then((data) => {
        if (fetchId !== reviewsFetchIdRef.current) return;
        setApiReviews((data.reviews || []).map(normalizeReview));
      })
      .catch(() => {
        if (fetchId !== reviewsFetchIdRef.current) return;
        setApiReviews([]);
      });
  }, [selectedItem?.sellerId]);

  useEffect(() => {
    setApiReviews(null);
    fetchSellerReviews();
  }, [fetchSellerReviews]);

  const [aiQuestion, setAiQuestion] = useState('');
  const [aiAnswer, setAiAnswer] = useState('');
  const [aiBusy, setAiBusy] = useState(false);
  const [guide, setGuide] = useState('');
  const [guideBusy, setGuideBusy] = useState(false);

  useEffect(() => {
    checkoutKeyRef.current = null;
  }, [selectedItem?.id, checkoutMethod, fulfillmentMethod, internationalCard, giftCode, useSavedCard, savedMethods, shippingAddressId]);

  const pickupAvailable = selectedItem
    && selectedItem.pickup_available !== false
    && selectedItem.pickupAvailable !== false;

  useEffect(() => {
    if (!pickupAvailable && fulfillmentMethod === 'pickup') setFulfillmentMethod('shipping');
  }, [pickupAvailable, fulfillmentMethod]);

  const askAi = async () => {
    if (!selectedItem) return;
    const q = aiQuestion.trim();
    if (!q) {
      addToast('Type a question first', 'error');
      return;
    }
    setAiBusy(true);
    try {
      const res = await api.ai.question(selectedItem.id, q);
      setAiAnswer(res.answer);
    } catch (err) {
      addToast(err.message || 'AI assistant unavailable', 'error');
    } finally {
      setAiBusy(false);
    }
  };

  const checkPrice = async () => {
    if (!selectedItem) return;
    setGuideBusy(true);
    try {
      const res = await api.ai.priceGuide(selectedItem.id);
      setGuide(res.advice);
    } catch (err) {
      addToast(err.message || 'Price guide unavailable', 'error');
    } finally {
      setGuideBusy(false);
    }
  };

  useEffect(() => {
    if (!selectedItem?.isAuction || !selectedItem.auctionEndsAt) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [selectedItem?.id, selectedItem?.isAuction, selectedItem?.auctionEndsAt]);

  useEffect(() => {
    if (!selectedItem?.isAuction || !selectedItem.id) return;
    setBids(null);
    api.items.bids(selectedItem.id)
      .then((r) => setBids(r.bids || []))
      .catch(() => setBids([]));
  }, [selectedItem?.id, selectedItem?.isAuction]);

  const resetCheckout = () => {
    setShowCheckout(false);
    setCheckoutMethod('card');
    setInternationalCard(false);
    setAvailableMethods(null);
    setWalletCredit(0);
    setGiftCode('');
    setCheckoutBusy(false);
    setCheckoutBreakdown(null);
    setCheckoutResult(null);
    setCheckoutBank(null);
    setCheckoutError('');
    setSavedMethods([]);
    setUseSavedCard(false);
    setShippingAddressId('');
    setCheckoutOrderId('');
  };

  const handleAddToCart = async () => {
    if (!selectedItem) return;
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    try {
      await addToCart(selectedItem.id);
      addToast('Added to cart', 'success');
    } catch (err) {
      addToast(err.message || 'Could not add to cart', 'error');
    }
  };

  const openOfferModal = () => {
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    setOfferAmount(effectivePrice(selectedItem) || '');
    setOfferMessage('');
    setShowOfferModal(true);
  };

  const handleMakeOffer = async () => {
    const cents = Math.round(Number(offerAmount) * 100);
    if (!cents || cents <= 0) { addToast('Enter a valid offer amount', 'error'); return; }
    setOfferBusy(true);
    try {
      await api.offers.create({ itemId: selectedItem.id, amountCents: cents, message: offerMessage.trim() });
      addToast('Offer sent to seller!', 'success');
      setShowOfferModal(false);
    } catch (err) {
      addToast(err.message || 'Could not send offer', 'error');
    } finally {
      setOfferBusy(false);
    }
  };

  const handleBuyClick = () => {
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    setCheckoutResult(null);
    setCheckoutError('');
    setCheckoutOrderId('');
    checkoutKeyRef.current = null;
    setCheckoutMethod('card');
    setFulfillmentMethod('shipping');
    api.payments.methods().then((r) => setSavedMethods(r.methods || [])).catch(() => {});
    api.payments.options().then((r) => {
      const methods = (r.methods || []).filter((m) => m.enabled !== false);
      setAvailableMethods(methods);
      if (methods.length) {
        const preferred = ['card', 'bank_transfer', 'paystack_bank', 'bank', 'ussd', 'mobile_money', 'qr', 'gift_card'].filter((id) => methods.some((m) => m.id === id));
        setCheckoutMethod(preferred[0]);
      }
      setWalletCredit(r.creditCents ?? methods.find((m) => m.id === 'gift_card')?.creditCents ?? 0);
    }).catch(() => {
      setAvailableMethods([
        { id: 'card', name: 'Card / Paystack', enabled: true },
        { id: 'gift_card', name: 'Gift Card / Store Credit', enabled: true },
      ]);
    });
    setShowCheckout(true);
  };

  const handleCheckout = async () => {
    if (!selectedItem) return;
    if (fulfillmentMethod === 'shipping' && !shippingAddressId) {
      setCheckoutError('Add a shipping address before checking out.');
      return;
    }
    setCheckoutBusy(true);
    setCheckoutError('');
    setCheckoutBreakdown(null);
    const checkoutKey = checkoutKeyRef.current || api.newCheckoutKey();
    checkoutKeyRef.current = checkoutKey;
    try {
      const payload = {
        itemId: selectedItem.id,
        method: checkoutMethod,
        fulfillmentMethod,
        shippingAddressId,
        internationalCard,
      };
      if (checkoutMethod === 'gift_card') {
        payload.giftCardCode = giftCode.trim();
      }
      const defaultCard = savedMethods.find((m) => m.is_default) || savedMethods[0];
      if (useSavedCard && defaultCard) payload.paymentMethodId = defaultCard.id;
      const res = await api.payments.createIntent(payload, checkoutKey);
      setCheckoutBreakdown({
        merchandiseCents: res.merchandiseCents ?? Math.round(displayPrice * 100),
        shippingCents: res.shippingCents ?? 0,
        taxCents: res.taxCents ?? 0,
        fxCents: res.fxCents ?? 0,
        processingFeeCents: res.processingFeeCents ?? 0,
        creditCents: res.creditCents ?? 0,
        totalCents: res.amountCents ?? res.totalCents ?? Math.round(displayPrice * 100),
        chargeCents: res.chargeCents ?? Math.max(0, (res.amountCents ?? res.totalCents ?? Math.round(displayPrice * 100)) - (res.creditCents ?? 0)),
        currency: res.currency || selectedItem?.currency || 'NGN',
      });

      // Store credit / demo / one-tap saved-card charges land in escrow as
      // `pending` — the buyer releases them from Payments once they confirm
      // delivery, which is also what unlocks leaving a review for the seller.
      if (res.paid || res.demo) {
        markAsSold(selectedItem.id);
        setCheckoutOrderId(res.orderId || '');
        setCheckoutResult(res);
        setCheckoutBusy(false);
        checkoutKeyRef.current = null;
            addToast('Payment held in escrow — confirm delivery in Payments to release it.', 'success');
        return;
      }

      if (checkoutMethod === 'gift_card') {
        setCheckoutOrderId(res.orderId || '');
        setCheckoutResult(res);
        return;
      }

      // In-app bank transfer: show the minted account number instead of a popup.
      if (res.bankTransfer) {
        setCheckoutBank({
          reference: res.reference || res.transactionId,
          bankTransfer: res.bankTransfer,
          orderId: res.orderId,
        });
        setCheckoutBusy(false);
        return;
      }

      // Real Paystack charge - open the Paystack Pop checkout.
      await payWithCard({
        publicKey: res.publicKey,
        email: authUser?.email || '',
        amountCents: res.chargeCents || res.amountCents,
        currency: res.currency,
        reference: res.reference || res.transactionId,
        accessCode: res.accessCode,
        channels: res.channels,
        authorizationUrl: res.authorizationUrl,
        onSuccess: async () => {
          const verified = await api.payments.verify(res.reference || res.transactionId);
          if (verified?.status === 'pending') {
            markAsSold(selectedItem.id);
            setCheckoutOrderId(res.orderId || '');
            setCheckoutResult({ ...verified, orderId: res.orderId });
            setCheckoutBusy(false);
            checkoutKeyRef.current = null;
        addToast('Payment held in escrow — confirm delivery in Payments to release it.', 'success');
          }
        },
        onClose: () => {
          addToast('Payment cancelled. You can retry any time.', 'info');
          setCheckoutBusy(false);
        },
        onError: (err) => {
          setCheckoutError(err.message || 'Payment failed');
          setCheckoutBusy(false);
        },
      });
    } catch (err) {
      setCheckoutError(err.message || 'Payment failed');
      setCheckoutBusy(false);
    }
  };

  const copyToClipboard = (text, label) => {
    navigator.clipboard.writeText(text).then(() => {
      addToast(`${label} copied`, 'success');
    }).catch(() => {
      addToast(`Could not copy ${label}`, 'error');
    });
  };

  const formatBreakdownCents = (cents) => formatPrice((cents || 0) / 100, checkoutBreakdown?.currency);

  const renderCheckoutBreakdown = () => checkoutBreakdown && (
    <div className="checkout-fee-breakdown">
      <div className="checkout-fee-breakdown-row"><span>Merchandise</span><span>{formatBreakdownCents(checkoutBreakdown.merchandiseCents)}</span></div>
      <div className="checkout-fee-breakdown-row"><span>Shipping</span><span>{formatBreakdownCents(checkoutBreakdown.shippingCents)}</span></div>
      <div className="checkout-fee-breakdown-row"><span>Tax</span><span>{formatBreakdownCents(checkoutBreakdown.taxCents)}</span></div>
      <div className="checkout-fee-breakdown-row"><span>FX spread</span><span>{formatBreakdownCents(checkoutBreakdown.fxCents)}</span></div>
      <div className="checkout-fee-breakdown-row"><span>Processing fee</span><span>{formatBreakdownCents(checkoutBreakdown.processingFeeCents)}</span></div>
      <div className="checkout-fee-breakdown-row"><span>Store credit</span><span>-{formatBreakdownCents(checkoutBreakdown.creditCents)}</span></div>
      <div className="checkout-fee-breakdown-row checkout-fee-breakdown-total"><span>Charged</span><span>{formatBreakdownCents(checkoutBreakdown.chargeCents)}</span></div>
    </div>
  );

  const handleTouchStart = (e) => {
    setTouchStart(e.touches[0].clientX);
  };

  const handleTouchEnd = (e) => {
    if (touchStart === null) return;
    const diff = touchStart - e.changedTouches[0].clientX;
    const threshold = 50;
    if (Math.abs(diff) > threshold) {
      if (diff > 0 && currentImageIndex < selectedItem.images.length - 1) {
        setCurrentImageIndex((prev) => prev + 1);
      } else if (diff < 0 && currentImageIndex > 0) {
        setCurrentImageIndex((prev) => prev - 1);
      }
    }
    setTouchStart(null);
  };

  const handleMessage = () => {
    addConversation(selectedItem.id, selectedItem.sellerId);
    setSelectedItem(null);
    setActiveTab('chat');
  };

  const handleShareLocation = useCallback(() => {
    if (!navigator.geolocation) {
      addToast('Geolocation is not supported', 'error');
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (position) => {
        const { latitude, longitude } = position.coords;
        const mapUrl = `https://www.google.com/maps?q=${latitude},${longitude}`;
        navigator.clipboard.writeText(mapUrl).then(() => {
          addToast('Location link copied! Share it with the seller', 'success');
        }).catch(() => {
          addToast(`Share your location: ${mapUrl}`, 'info');
        });
      },
      () => {
        addToast('Could not get location. Please enable location access.', 'error');
      }
    );
  }, [addToast]);

  const similarItems = useMemo(() => {
    if (!selectedItem) return [];
    return items
      .filter(i => i.id !== selectedItem.id && i.category === selectedItem.category && i.status === 'active')
      .slice(0, 6);
  }, [items, selectedItem]);

  useEffect(() => {
    if (!selectedItem) return;
    incrementItemViews(selectedItem.id);
  }, [selectedItem, incrementItemViews]);

  const handleShare = useCallback(() => {
    const text = `${selectedItem.title} — $${selectedItem.price} on TradeHub`;
    if (navigator.share) {
      navigator.share({ title: text, text, url: window.location.href }).catch(() => {});
    } else {
      navigator.clipboard.writeText(text).then(() => {
        addToast('Item info copied to clipboard!', 'success');
      }).catch(() => {
        addToast('Could not copy to clipboard', 'error');
      });
    }
  }, [selectedItem, addToast]);

  if (!selectedItem) {
    setActiveTab('home');
    return null;
  }

  const seller = getUser(selectedItem.sellerId);

  const sellerReviews = apiReviews !== null ? apiReviews : getReviewsForUser(seller.id);
  const sellerRating = selectedItem.seller_rating
    || (sellerReviews.length
      ? Math.round((sellerReviews.reduce((sum, r) => sum + (r.rating || 0), 0) / sellerReviews.length) * 10) / 10
      : getUserRating(seller.id));
  // Ownership has to be judged against the signed-in account. `currentUser` from
  // services/api is a fixed demo fixture with id 'user-1', so comparing against
  // it never matched a real seller and the owner always saw the buyer actions.
  const viewerId = authUser?.id || null;
  const isOwnItem = !!viewerId && selectedItem.sellerId === viewerId;
  const distance = getDistanceFromUser(selectedItem.location.lat, selectedItem.location.lng);
  const hasSale = selectedItem.salePrice && selectedItem.salePrice > 0 && selectedItem.salePrice < selectedItem.price;
  const saleEnded = selectedItem.saleEndsAt && new Date(selectedItem.saleEndsAt) < new Date();
  const showSale = hasSale && !saleEnded;
  const displayPrice = showSale ? selectedItem.salePrice : selectedItem.price;

  const getItemShareUrl = () => {
    try {
      return `${window.location.origin}${window.location.pathname}?item=${encodeURIComponent(selectedItem.id)}`;
    } catch {
      return window.location.href;
    }
  };

  const buildShareLinks = () => {
    if (!selectedItem) return [];
    const url = getItemShareUrl();
    const title = selectedItem.title;
    const price = formatPrice(displayPrice, selectedItem?.currency);
    const text = `${title} — ${price} on TradeHub`;
    return [
      { id: 'facebook', name: 'Facebook', url: `https://www.facebook.com/sharer/sharer.php?u=${encodeURIComponent(url)}`, color: '#1877F2' },
      { id: 'x', name: 'X (Twitter)', url: `https://twitter.com/intent/tweet?text=${encodeURIComponent(text)}&url=${encodeURIComponent(url)}`, color: '#7A8599' },
      { id: 'whatsapp', name: 'WhatsApp', url: `https://wa.me/?text=${encodeURIComponent(`${text} ${url}`)}`, color: '#25D366' },
      { id: 'telegram', name: 'Telegram', url: `https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(text)}`, color: '#26A5E4' },
      { id: 'email', name: 'Email', url: `mailto:?subject=${encodeURIComponent(title)}&body=${encodeURIComponent(`${text}\n${url}`)}`, color: '#EA4335' },
    ];
  };

  const handleSocialShare = (shareUrl) => {
    window.open(shareUrl, '_blank', 'noopener,noreferrer,width=640,height=560');
  };

  const handleCopyLink = () => {
    copyToClipboard(getItemShareUrl(), 'Link');
  };

  const isAuction = !!selectedItem.isAuction;
  const auctionEnded = selectedItem.auctionEndsAt && new Date(selectedItem.auctionEndsAt) <= new Date(now);
  const auctionActive = isAuction && selectedItem.auctionStatus !== 'ended' && !auctionEnded;
  const currentBid = selectedItem.currentBid ?? selectedItem.startingBid ?? selectedItem.price;
  const minBid = currentBid + (selectedItem.minIncrement || 1);
  const currentBidder = selectedItem.currentBidderId ? getUser(selectedItem.currentBidderId) : null;
  const scrollToAuction = () => auctionRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });

  const auctionCountdown = (() => {
    if (!selectedItem.auctionEndsAt) return null;
    const diff = new Date(selectedItem.auctionEndsAt) - new Date(now);
    if (diff <= 0) return 'Ended';
    const d = Math.floor(diff / 86400000);
    const h = Math.floor((diff % 86400000) / 3600000);
    const m = Math.floor((diff % 3600000) / 60000);
    const s = Math.floor((diff % 60000) / 1000);
    return d > 0 ? `${d}d ${h}h ${m}m ${s}s` : `${h}h ${m}m ${s}s`;
  })();

  const handlePlaceBid = async () => {
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    if (!auctionActive) {
      addToast('This auction has ended', 'error');
      return;
    }
    const amount = parseFloat(bidAmount);
    if (!amount || amount < minBid) {
      addToast(`Bid must be at least ${formatPrice(minBid, selectedItem?.currency)}`, 'error');
      return;
    }
    setBidBusy(true);
    try {
      const res = await api.items.bid(selectedItem.id, amount);
      updateItem(selectedItem.id, {
        currentBid: amount,
        currentBidderId: viewerId,
      });
      addToast(res.message || 'Bid placed!', 'success');
    } catch (err) {
      updateItem(selectedItem.id, {
        currentBid: amount,
        currentBidderId: viewerId,
      });
      addToast('Demo mode: bid recorded locally', 'success');
    } finally {
      setBidBusy(false);
    }
    setBidAmount('');
    setBids((prev) => {
      const bid = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        amount,
        bidder_name: authUser?.name || 'You',
        bidder_avatar: authUser?.avatar || null,
        created_at: new Date().toISOString(),
      };
      return [bid, ...(prev || [])].sort((a, b) => b.amount - a.amount);
    });
  };

  const openEditModal = () => {
    setEditForm({
      title: selectedItem.title || '',
      description: selectedItem.description || '',
      price: String(selectedItem.price ?? ''),
      category: selectedItem.category || 'other',
      condition: selectedItem.condition || 'good',
      quantity: String(selectedItem.quantity ?? 1),
    });
    setShowEditModal(true);
  };

  // The context helpers only touch local state, so every owner action has to
  // persist through the API first. Otherwise the listing silently reverts the
  // next time the tab reloads and re-fetches the listings.
  const handleSaveEdit = async () => {
    if (!editForm.title.trim()) {
      addToast('Title is required', 'error');
      return;
    }
    const price = Number(editForm.price);
    if (!price || price <= 0) {
      addToast('Enter a valid price', 'error');
      return;
    }
    const quantity = Math.max(1, parseInt(editForm.quantity, 10) || 1);
    setEditBusy(true);
    try {
      await api.items.update(selectedItem.id, {
        title: editForm.title.trim(),
        description: editForm.description.trim(),
        price,
        category: editForm.category,
        condition: editForm.condition,
        quantity,
      });
      updateItem(selectedItem.id, {
        title: editForm.title.trim(),
        description: editForm.description.trim(),
        price,
        category: editForm.category,
        condition: editForm.condition,
        quantity,
      });
      setShowEditModal(false);
      addToast('Listing updated', 'success');
    } catch (err) {
      addToast(err.message || 'Could not update listing', 'error');
    } finally {
      setEditBusy(false);
    }
  };

  const handleDelete = async () => {
    setDeleteBusy(true);
    try {
      await api.items.delete(selectedItem.id);
      deleteItem(selectedItem.id);
      setShowDeleteConfirm(false);
      setSelectedItem(null);
      setActiveTab('profile');
      addToast('Listing deleted', 'success');
    } catch (err) {
      addToast(err.message || 'Could not delete listing', 'error');
    } finally {
      setDeleteBusy(false);
    }
  };

  const handleBoost = async () => {
    setBoostBusy(true);
    const expiresAt = new Date(Date.now() + boostDays * 86400000).toISOString();
    try {
      await api.items.update(selectedItem.id, { boosted: true, boost_expires_at: expiresAt });
      updateItem(selectedItem.id, { boosted: true, boostExpiresAt: expiresAt });
      setShowBoostModal(false);
      addToast(`Listing boosted for ${boostDays} days`, 'success');
    } catch (err) {
      addToast(err.message || 'Could not boost listing', 'error');
    } finally {
      setBoostBusy(false);
    }
  };

  const handleMarkSold = async () => {
    setSoldBusy(true);
    try {
      await api.items.update(selectedItem.id, { status: 'sold' });
      markAsSold(selectedItem.id);
      setSelectedItem(null);
      setActiveTab('profile');
      addToast('Listing marked as sold', 'success');
    } catch (err) {
      addToast(err.message || 'Could not mark as sold', 'error');
    } finally {
      setSoldBusy(false);
    }
  };

  const handleUnlist = async () => {
    try {
      await api.items.update(selectedItem.id, { status: 'draft' });
      updateItem(selectedItem.id, { status: 'draft' });
      addToast('Listing unpublished. Find it under Drafts.', 'success');
    } catch (err) {
      addToast(err.message || 'Could not unpublish listing', 'error');
    }
  };

  const handleReport = async () => {
    const reason = reportCategory === 'Other' && reportDetails.trim() ? reportDetails.trim() : reportCategory;
    if (!reason) return;
    try {
      await api.reports.create({ itemId: selectedItem?.id, reason, description: reportDetails });
      addToast('Report submitted. Our team will review it shortly.', 'success');
      setShowReportModal(false);
      setReportCategory('');
      setReportDetails('');
    } catch (err) {
      addToast(err.message || 'Failed to submit report', 'error');
    }
  };

  const handleSubmitReview = async () => {
    if (reviewBusy) return;
    setReviewBusy(true);
    try {
      await api.reviews.create({
        revieweeId: seller.id,
        itemId: selectedItem?.id,
        rating: reviewRating,
        text: reviewText.trim(),
      });
      addToast('Review posted — thanks for sharing!', 'success');
      setShowReviewModal(false);
      setReviewText('');
      setReviewRating(5);
      fetchSellerReviews();
    } catch (err) {
      // The server enforces real transactions between reviewer and reviewee;
      // its message (e.g. "You can only review a user after a completed
      // transaction") is what the user needs to see.
      addToast(err?.message || 'Could not post the review', 'error');
    } finally {
      setReviewBusy(false);
    }
  };

  const displayMethods = availableMethods ?? [
    { id: 'card', name: 'Card / Paystack', enabled: true },
    { id: 'gift_card', name: 'Gift Card / Store Credit', enabled: true },
  ];
  const defaultCard = savedMethods.find((m) => m.is_default) || savedMethods[0];

  const renderMethodIcon = (id) => {
    switch (id) {
      case 'card':
        return (
          <span className="checkout-method-icon card">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <rect x="1" y="4" width="22" height="16" rx="2" ry="2" />
              <line x1="1" y1="10" x2="23" y2="10" />
            </svg>
          </span>
        );
      case 'gift_card':
        return (
          <span className="checkout-method-icon wallet">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M21 12V7H5a2 2 0 0 1 0-4h14v4" />
              <path d="M3 5v14a2 2 0 0 0 2 2h16v-5" />
              <path d="M18 12a2 2 0 0 0 0 4h4v-4z" />
            </svg>
          </span>
        );
      case 'bank':
      case 'paystack_bank':
      case 'bank_transfer':
        return (
          <span className="checkout-method-icon bank">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <line x1="3" y1="21" x2="21" y2="21" />
              <line x1="3" y1="10" x2="21" y2="10" />
              <polygon points="2,4 12,1 22,4 12,7" />
              <line x1="5" y1="10" x2="5" y2="21" />
              <line x1="12" y1="10" x2="12" y2="21" />
              <line x1="19" y1="10" x2="19" y2="21" />
            </svg>
          </span>
        );
      default:
        return (
          <span className="checkout-method-icon card">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <rect x="1" y="4" width="22" height="16" rx="2" ry="2" />
              <line x1="1" y1="10" x2="23" y2="10" />
            </svg>
          </span>
        );
    }
  };

  return (
    <div className="page item-detail-page">
      <div className="detail-image-gallery" onTouchStart={handleTouchStart} onTouchEnd={handleTouchEnd}>
        <button
          className="back-btn header-btn"
          style={{ position: 'absolute', top: 16, left: 16, zIndex: 10 }}
          onClick={() => {
            setSelectedItem(null);
            setActiveTab('home');
          }}
        >
          <ArrowLeftIcon size={20} />
        </button>

        <div style={{ position: 'absolute', top: 16, right: 16, display: 'flex', gap: 8, zIndex: 10 }}>
          <button
            className="header-btn"
            onClick={() => toggleFavorite(selectedItem.id)}
            style={{ background: isFavorite(selectedItem.id) ? 'var(--accent)' : 'rgba(0,0,0,0.5)' }}
          >
            <HeartIcon size={20} filled={isFavorite(selectedItem.id)} />
          </button>
          <button className="header-btn" style={{ background: 'rgba(0,0,0,0.5)' }} onClick={() => setShowShareModal(true)}>
            <ShareIcon size={20} />
          </button>
        </div>

        <img
          src={selectedItem.images[currentImageIndex]}
          alt={selectedItem.title}
          className="detail-main-image"
          onClick={() => setShowLightbox(true)}
        />
        {selectedItem.images.length > 1 && (
          <div className="detail-image-thumbs">
            {selectedItem.images.map((img, index) => (
              <button
                key={index}
                type="button"
                className={`detail-image-thumb ${index === currentImageIndex ? 'active' : ''}`}
                onClick={() => setCurrentImageIndex(index)}
                aria-label={`View photo ${index + 1} of ${selectedItem.images.length}`}
              >
                <img src={img} alt="" />
              </button>
            ))}
          </div>
        )}
      </div>
      {selectedItem.videoUrl && (
        <div className="detail-video-wrapper">
          <video src={selectedItem.videoUrl} controls preload="metadata" className="detail-main-video" />
        </div>
      )}

      <div className="detail-content">
        <div className="detail-price-row">
          {showSale ? (
            <>
              <div className="detail-price detail-price--sale">{formatPrice(selectedItem.salePrice, selectedItem.currency)}</div>
              <div className="detail-price--original">{formatPrice(selectedItem.price, selectedItem.currency)}</div>
              <span className="detail-sale-badge">
                {Math.round((1 - selectedItem.salePrice / selectedItem.price) * 100)}% OFF
              </span>
            </>
          ) : (
            <div className="detail-price">{formatPrice(selectedItem.price, selectedItem.currency)}</div>
          )}
        </div>
        <h1 className="detail-title">{selectedItem.title}</h1>

        {isAuction && (
          <div className="auction-panel" ref={auctionRef}>
            <div className="auction-header">
              <span className="auction-badge">
                <i className="bi bi-hammer" />
                Auction
              </span>
              <span className={`auction-status ${auctionActive ? 'live' : 'ended'}`}>
                {auctionActive ? 'Open for bids' : 'Ended'}
              </span>
            </div>
            <div className="auction-bid-row">
              <div className="auction-bid-current">
                <span className="auction-label">Current Bid</span>
                <span className="auction-current-bid">{formatPrice(currentBid, selectedItem?.currency)}</span>
                {currentBidder && <span className="auction-leader">by {currentBidder.name}</span>}
                {!currentBidder && <span className="auction-leader">No bids yet</span>}
              </div>
              <div className="auction-time">
                <ClockIcon size={18} />
                <div>
                  <span className="auction-label">{auctionCountdown === 'Ended' ? 'Auction ended' : 'Ends in'}</span>
                  <span className="auction-countdown">{auctionCountdown}</span>
                </div>
              </div>
            </div>
            {!isOwnItem && auctionActive && (
              <div className="auction-bid-form">
                <input
                  type="number"
                  className="input auction-bid-input"
                  placeholder={`Min ${formatPrice(minBid, selectedItem?.currency)}`}
                  value={bidAmount}
                  onChange={(e) => setBidAmount(e.target.value)}
                />
                <button className="auction-bid-btn" disabled={bidBusy} onClick={handlePlaceBid}>
                  {bidBusy ? 'Placing...' : 'Place Bid'}
                </button>
              </div>
            )}
            <p className="auction-min-hint">Minimum bid: {formatPrice(minBid, selectedItem?.currency)}</p>
            {bids && bids.length > 0 && (
              <div className="auction-bids-list">
                <span className="auction-label">Recent bids</span>
                {bids.slice(0, 10).map((b) => (
                  <div key={b.id || b.created_at} className="auction-bid-entry">
                    <Avatar src={b.bidder_avatar} alt={b.bidder_name} size="sm" />
                    <span className="auction-bidder-name">{b.bidder_name}</span>
                    <span className="auction-bid-amount">{formatPrice(b.amount, selectedItem?.currency)}</span>
                    <span className="auction-bid-time">{formatDate(b.created_at)}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        <div className="detail-meta">
          <span className="detail-meta-item">
            <PinIcon />
            {selectedItem.location.address || 'Local pickup'}
          </span>
          {distance && (
            <span className="detail-meta-item">
              {formatDistance(distance)} away
            </span>
          )}
          <span className="detail-meta-item">
            <EyeIcon />
            {selectedItem.views} views
          </span>
          {selectedItem.condition && (
            <span className="detail-meta-item" style={{ color: 'var(--accent)' }}>
              {conditionLabels[selectedItem.condition]}
            </span>
          )}
        </div>

        <div className="detail-trust-note">
          <ShieldIcon size={16} />
          <span>Escrow protected. Pay only when the handoff is confirmed.</span>
        </div>

        <p className="detail-description">{selectedItem.description}</p>

        <div className="detail-card detail-card--ai">
          <div className="ai-assist-head">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M12 2l1.9 5.6L19.5 9l-5.6 1.9L12 16.5l-1.9-5.6L4.5 9l5.6-1.4L12 2zM19 14l.9 2.6 2.6.9-2.6.9-.9 2.6-.9-2.6-2.6-.9 2.6-.9.9-2.6z" />
            </svg>
            <span>AI Assistant</span>
          </div>
          <div className="ai-assist-actions">
            <button type="button" className="ai-assist-btn" onClick={checkPrice} disabled={guideBusy}>
              {guideBusy ? 'Checking price…' : 'Is this fairly priced?'}
            </button>
          </div>
          {guide && <div className="ai-assist-answer">{guide}</div>}
          <div className="ai-assist-ask">
            <input
              type="text"
              className="ai-assist-input"
              placeholder="Ask anything about this item…"
              value={aiQuestion}
              onChange={(e) => setAiQuestion(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') askAi(); }}
            />
            <button type="button" className="ai-assist-send" onClick={askAi} disabled={aiBusy || !aiQuestion.trim()}>
              {aiBusy ? '…' : 'Ask'}
            </button>
          </div>
          {aiAnswer && <div className="ai-assist-answer">{aiAnswer}</div>}
        </div>

        {selectedItem.quantity > 1 && (
          <div className="detail-stock-info">
            <span className="detail-stock-badge">{selectedItem.quantity} in stock</span>
          </div>
        )}

        {selectedItem.variants && selectedItem.variants.length > 0 && (
          <div className="detail-variants">
            <h4 className="detail-variants-title">Variants</h4>
            {selectedItem.variants.map((v, i) => (
              <div key={i} className="detail-variant-row">
                <span className="detail-variant-name">{v.name}:</span>
                <div className="detail-variant-values">
                  {v.values.map((opt, j) => (
                    <span key={j} className="detail-variant-chip">{opt.value}</span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}

        {selectedItem.priceHistory && (
          <PriceChart priceHistory={selectedItem.priceHistory} currentPrice={displayPrice} />
        )}

        <ListingAttributes itemId={selectedItem.id} attributes={selectedItem.attributes} />

        <CompsPanel itemId={selectedItem.id} />

        <div className="seller-card-detail">
          <Avatar src={seller.avatar} alt={seller.name} size="lg" verified={seller.verified} />
          <div className="seller-info">
            <div className="seller-name">
              {seller.name}
              {selectedItem.seller_identity_verified && (
                <span className="seller-verified-badge" title="Identity verified by TradeHub">
                  <CheckIcon size={13} />
                  Verified
                </span>
              )}
            </div>
            <div className="seller-rating">
              <Rating value={sellerRating} size="sm" />
              <span className="seller-reviews">
                {sellerRating || 'New'} ({sellerReviews.length} reviews)
              </span>
            </div>
            <TrustBadge userId={seller.id} />
          </div>
          <button className="seller-view-btn" onClick={() => window.dispatchEvent(new CustomEvent('openSellerProfile', { detail: seller.id }))}>View</button>
        </div>

        {!isOwnItem && sellerReviews.length > 0 && (
          <div className="reviews-section">
            <div className="reviews-section-header">
              <h3 className="reviews-section-title">Seller Reviews</h3>
              <button className="see-all-btn" onClick={() => setShowAllReviews(!showAllReviews)}>
                {showAllReviews ? 'Show Less' : 'See All'}
              </button>
            </div>
            {(showAllReviews ? sellerReviews : sellerReviews.slice(0, 2)).map((review) => (
              <div key={review.id} className="mini-review-card">
                <div className="mini-review-header">
                  <span className="mini-review-name">
                    {review.reviewerName || `User ${String(review.reviewerId || '').slice(-4)}`}
                  </span>
                  <Rating value={review.rating} size="sm" />
                  {review.verified && <span className="mini-review-verified">Verified purchase</span>}
                  <span className="mini-review-date">{formatDate(review.createdAt)}</span>
                </div>
                {review.text && <p className="mini-review-text">{review.text}</p>}
              </div>
            ))}
          </div>
        )}

        {!isOwnItem && <MeetupPanel itemId={selectedItem.id} />}
      </div>

      <AdBanner />

      {similarItems.length > 0 && (
        <div className="section-block-detail">
          <div className="section-header-detail">
            <h3 className="section-title-detail">Similar Items</h3>
            <span className="section-subtitle-detail">More in {selectedItem.category}</span>
          </div>
          <div className="horizontal-scroll-detail">
            {similarItems.map(item => (
              <div key={item.id} className="mini-item-card-detail" onClick={() => setSelectedItem(item)}>
                <div className="mini-item-image-detail">
                  <img src={item.images?.[0]} alt={item.title} />
                </div>
                <div className="mini-item-info-detail">
                  <span className="mini-item-title-detail">{item.title}</span>
                  <span className="mini-item-price-detail">{formatPrice(item.price, item.currency)}</span>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {isOwnItem && selectedItem.status === 'active' && (
        <div className="detail-actions owner-actions">
          <button className="detail-action-btn secondary" onClick={openEditModal}>
            <EditIcon size={20} />
            Edit
          </button>
          <button className="detail-action-btn secondary" onClick={() => setShowBoostModal(true)}>
            <ZapIcon size={20} />
            Boost
          </button>
          <button className="detail-action-btn secondary" onClick={() => setShowShareModal(true)}>
            <ShareIcon size={20} />
            Share
          </button>
          <button
            className="detail-action-btn primary"
            onClick={handleMarkSold}
            disabled={soldBusy}
          >
            <CheckIcon size={20} />
            {soldBusy ? '…' : 'Sold'}
          </button>
          <button className="detail-action-btn secondary danger-outline" onClick={() => setShowDeleteConfirm(true)}>
            <TrashIcon size={20} />
            Delete
          </button>
        </div>
      )}

      {isOwnItem && selectedItem.status === 'draft' && (
        <div className="detail-actions owner-actions">
          <button className="detail-action-btn secondary" onClick={openEditModal}>
            <EditIcon size={20} />
            Edit
          </button>
          <button className="detail-action-btn primary" onClick={handleUnlist}>
            <TrendingUpIcon size={20} />
            Publish
          </button>
          <button className="detail-action-btn secondary danger-outline" onClick={() => setShowDeleteConfirm(true)}>
            <TrashIcon size={20} />
            Delete
          </button>
        </div>
      )}

      {!isOwnItem && selectedItem.status === 'active' && (
        <div className="detail-action-groups">
          <div className="detail-actions detail-actions--primary">
            {isAuction && auctionActive ? (
              <button className="detail-action-btn primary buy-now-btn" onClick={scrollToAuction}>
                <ClockIcon size={20} />
                Place Bid
              </button>
            ) : (
              <button className="detail-action-btn primary buy-now-btn" onClick={handleBuyClick}>
                <CardIcon size={20} />
                Buy Now
              </button>
            )}
          </div>
          <div className="detail-actions detail-actions--secondary">
            {!isAuction && (
              <button className="detail-action-btn secondary" onClick={handleAddToCart}>
                <PackageIcon size={20} />
                Add to Cart
              </button>
            )}
            {!isAuction && (
              <button className="detail-action-btn secondary" onClick={openOfferModal}>
                <ShieldIcon size={20} />
                Make Offer
              </button>
            )}
            <button className="detail-action-btn secondary" onClick={handleShareLocation}>
              <MapPinIcon size={20} />
              Share my location
            </button>
            <button className="detail-action-btn secondary" onClick={handleMessage}>
              <MessageIcon size={20} />
              Message
            </button>
          </div>
          <details className="detail-more-actions">
            <summary>More actions</summary>
            <div className="detail-more-actions-body">
              <button className="detail-more-action-btn" onClick={() => setShowReviewModal(true)}>
                <StarIcon size={18} />
                <span>Write a review</span>
              </button>
              <button className="detail-more-action-btn danger" onClick={() => setShowReportModal(true)}>
                <FlagIconSvg size={18} />
                <span>Report listing</span>
              </button>
            </div>
          </details>
        </div>
      )}

      {selectedItem.status === 'sold' && (
        <div className="detail-sold-banner">
          <ShieldIcon size={20} />
          <span>This item has been sold</span>
        </div>
      )}

      <Modal
        isOpen={showEditModal}
        onClose={() => setShowEditModal(false)}
        title="Edit Listing"
        footer={
          <Button block onClick={handleSaveEdit} disabled={editBusy}>
            {editBusy ? 'Saving…' : 'Save Changes'}
          </Button>
        }
      >
        {editForm && (
          <div className="owner-edit-form">
            <Input
              label="Title"
              value={editForm.title}
              maxLength={200}
              onChange={(e) => setEditForm({ ...editForm, title: e.target.value })}
            />
            <Textarea
              label="Description"
              value={editForm.description}
              maxLength={2000}
              onChange={(e) => setEditForm({ ...editForm, description: e.target.value })}
            />
            <Input
              label="Price"
              type="number"
              min="0"
              step="0.01"
              value={editForm.price}
              onChange={(e) => setEditForm({ ...editForm, price: e.target.value })}
            />
            <Select
              label="Category"
              options={categories.filter((c) => c.id !== 'all')}
              value={editForm.category}
              onChange={(e) => setEditForm({ ...editForm, category: e.target.value })}
            />
            <Select
              label="Condition"
              options={conditionOptions}
              value={editForm.condition}
              onChange={(e) => setEditForm({ ...editForm, condition: e.target.value })}
            />
            <Input
              label="Quantity"
              type="number"
              min="1"
              step="1"
              value={editForm.quantity}
              onChange={(e) => setEditForm({ ...editForm, quantity: e.target.value })}
            />
          </div>
        )}
      </Modal>

      <Modal
        isOpen={showDeleteConfirm}
        onClose={() => setShowDeleteConfirm(false)}
        title="Delete Listing"
        footer={
          <>
            <Button variant="secondary" onClick={() => setShowDeleteConfirm(false)} disabled={deleteBusy}>
              Cancel
            </Button>
            <Button
              block
              onClick={handleDelete}
              disabled={deleteBusy}
              style={{ background: 'var(--error)', color: 'white' }}
            >
              {deleteBusy ? 'Deleting…' : 'Delete Listing'}
            </Button>
          </>
        }
      >
        <p className="owner-confirm-text">
          This permanently removes <strong>{selectedItem.title}</strong>. Any offers and
          conversations about it stay in your inbox, but the listing cannot be restored.
        </p>
      </Modal>

      <Modal
        isOpen={showBoostModal}
        onClose={() => setShowBoostModal(false)}
        title="Boost Listing"
        footer={
          <Button block onClick={handleBoost} disabled={boostBusy}>
            {boostBusy ? 'Boosting…' : `Boost for ${boostDays} days`}
          </Button>
        }
      >
        <p className="owner-confirm-text">
          Boosted listings appear at the top of search and category results.
        </p>
        <div className="boost-days-row">
          {[3, 7, 14, 30].map((days) => (
            <button
              key={days}
              type="button"
              className={`boost-days-chip ${boostDays === days ? 'active' : ''}`}
              onClick={() => setBoostDays(days)}
            >
              {days}d
            </button>
          ))}
        </div>
      </Modal>

      <Modal
        isOpen={showReportModal}
        onClose={() => setShowReportModal(false)}
        title="Report Listing"
        footer={
          <Button block onClick={handleReport} disabled={!reportCategory || (reportCategory === 'Other' && !reportDetails.trim())}>
            Submit Report
          </Button>
        }
      >
        <div style={{ textAlign: 'center' }}>
          <p style={{ color: 'var(--text-secondary)', marginBottom: 16 }}>
            Why are you reporting this listing?
          </p>
          <select
            className="input"
            value={reportCategory}
            onChange={(e) => setReportCategory(e.target.value)}
            style={{ width: '100%', marginBottom: 12 }}
          >
            <option value="">Select a reason...</option>
            <option value="Spam">Spam</option>
            <option value="Counterfeit">Counterfeit or fake</option>
            <option value="Prohibited">Prohibited item</option>
            <option value="Incorrect category">Incorrect category</option>
            <option value="Duplicate">Duplicate listing</option>
            <option value="Other">Other</option>
          </select>
          {reportCategory === 'Other' && (
            <textarea
              className="input"
              style={{ minHeight: 80, width: '100%' }}
              placeholder="Describe the issue..."
              value={reportDetails}
              onChange={(e) => setReportDetails(e.target.value)}
            />
          )}
        </div>
      </Modal>

      <Modal
        isOpen={showReviewModal}
        onClose={() => setShowReviewModal(false)}
        title={`Review ${seller.name}`}
        footer={
          <Button block onClick={handleSubmitReview} disabled={reviewBusy}>
            {reviewBusy ? 'Submitting…' : 'Submit Review'}
          </Button>
        }
      >
        <div style={{ textAlign: 'center' }}>
          <p style={{ color: 'var(--text-secondary)', marginBottom: 16 }}>How was your experience?</p>
          <div className="review-modal-stars">
            {[1, 2, 3, 4, 5].map((star) => (
              <StarIcon
                key={star}
                size={40}
                filled={star <= reviewRating}
                onClick={() => setReviewRating(star)}
              />
            ))}
          </div>
          <textarea
            className="input"
            style={{ minHeight: 100, marginTop: 16 }}
            placeholder="Share details of your experience..."
            value={reviewText}
            onChange={(e) => setReviewText(e.target.value)}
          />
        </div>
      </Modal>
      
      <Modal
        isOpen={showShareModal}
        onClose={() => setShowShareModal(false)}
        title="Share this listing"
      >
        <div className="share-sheet">
          {navigator.share && (
            <button className="share-sheet-primary" onClick={() => { handleShare(); setShowShareModal(false); }}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <circle cx="18" cy="5" r="3" />
                <circle cx="6" cy="12" r="3" />
                <circle cx="18" cy="19" r="3" />
                <line x1="8.59" y1="13.51" x2="15.42" y2="17.49" />
                <line x1="15.41" y1="6.51" x2="8.59" y2="10.49" />
              </svg>
              Share via device
            </button>
          )}
          <div className="share-sheet-grid">
            {buildShareLinks().map((opt) => (
              <button
                key={opt.id}
                className="share-sheet-option"
                style={{ '--brand': opt.color }}
                onClick={() => handleSocialShare(opt.url)}
              >
                <span className="share-sheet-icon">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                    {opt.id === 'facebook' && <path d="M18 2h-3a5 5 0 0 0-5 5v3H7v4h3v8h4v-8h3l1-4h-4V7a1 1 0 0 1 1-1h3z" />}
                    {opt.id === 'x' && <><path d="M4 4l16 16" /><path d="M20 4L4 20" /></>}
                    {opt.id === 'whatsapp' && <><path d="M21 11.5a8.5 8.5 0 0 1-12.4 7.6L3 21l2-5.5A8.5 8.5 0 1 1 21 11.5z" /><path d="M9.5 9.5c.3 2 2 3.7 4 4l1.2-1.2 1.8 1" /></>}
                    {opt.id === 'telegram' && <><path d="M22 2L11 13" /><path d="M22 2l-7 20-4-9-9-4 20-7z" /></>}
                    {opt.id === 'email' && <><rect x="2" y="4" width="20" height="16" rx="2" /><path d="M22 7l-10 6L2 7" /></>}
                  </svg>
                </span>
                <span className="share-sheet-name">{opt.name}</span>
              </button>
            ))}
          </div>
          <button className="share-sheet-copy" onClick={handleCopyLink}>
            <CopyIcon size={18} />
            Copy link
          </button>
        </div>
      </Modal>

      {showLightbox && (
        <ImageLightbox
          images={selectedItem.images}
          initialIndex={currentImageIndex}
          onClose={() => setShowLightbox(false)}
        />
      )}

      <Modal
        isOpen={showCheckout}
        onClose={resetCheckout}
        title={checkoutResult ? 'Payment Complete' : checkoutBank ? 'Pay by Bank Transfer' : 'Checkout'}
        footer={
          checkoutResult ? (
            <Button block onClick={resetCheckout}>Done</Button>
          ) : checkoutBank ? (
            <Button block variant="secondary" onClick={() => setCheckoutBank(null)}>Choose another method</Button>
          ) : (
            <Button block onClick={handleCheckout} disabled={checkoutBusy}>
              {checkoutBusy ? 'Processing...' : `Pay ${formatPrice(displayPrice, selectedItem?.currency)}`}
            </Button>
          )
        }
      >
        {checkoutResult ? (
          <>
            <div className="checkout-confirm-note" style={{ fontWeight: 600 }}>
              <CheckIcon size={16} />
              <span>Payment received and held in escrow. The seller is notified and your order is on its way.</span>
            </div>
            {checkoutOrderId && (
              <p className="checkout-order-ref">Order #{checkoutOrderId.slice(0, 8).toUpperCase()}</p>
            )}
            {renderCheckoutBreakdown()}
          </>
        ) : checkoutBank ? (
          <>
            {renderCheckoutBreakdown()}
            <BankTransferPanel
              reference={checkoutBank.reference}
              details={checkoutBank.bankTransfer}
              onPaid={() => {
                markAsSold(selectedItem.id);
                setCheckoutOrderId(checkoutBank.orderId || '');
                setCheckoutBank(null);
                setCheckoutResult(true);
              }}
            />
          </>
        ) : (
          <div>
            <p className="checkout-price-line">Total <strong>{formatPrice(displayPrice, selectedItem?.currency)}</strong></p>
            <div className="buyer-protection-inline">
              <ShieldIcon size={18} />
              <div>
                <strong>TradeHub Buyer Protection</strong>
                <span>Your payment stays in escrow until you confirm the item matches its listing, or automatically after 7 days. Open a dispute before release if there is a problem.</span>
              </div>
            </div>

            <div className="checkout-fulfillment">
              <button
                type="button"
                className={`checkout-fulfillment-option ${fulfillmentMethod === 'shipping' ? 'active' : ''}`}
                onClick={() => setFulfillmentMethod('shipping')}
                disabled={checkoutBusy}
              >
                Shipping
              </button>
              <button
                type="button"
                className={`checkout-fulfillment-option ${fulfillmentMethod === 'pickup' ? 'active' : ''}`}
                onClick={() => setFulfillmentMethod('pickup')}
                disabled={checkoutBusy || !pickupAvailable}
              >
                Local pickup
              </button>
            </div>

            {fulfillmentMethod === 'shipping' ? (
              <ShippingAddressSelect
                value={shippingAddressId}
                onChange={setShippingAddressId}
                disabled={checkoutBusy}
              />
            ) : (
              <p className="checkout-fulfillment-note">Arrange pickup details with the seller after checkout.</p>
            )}

            <div className="checkout-methods">
              {displayMethods.map((m) => {
                const methodDesc =
                  m.id === 'card' ? 'Credit, debit, Verve' :
                  m.id === 'bank_transfer' ? 'Get a dedicated account number for this order' :
                  m.id === 'paystack_bank' || m.id === 'bank' ? (m.description || 'Pay via a dedicated bank account') :
                  m.id === 'ussd' ? 'Dial a USSD code to pay' :
                  m.id === 'mobile_money' ? 'Pay from your mobile money wallet' :
                  m.id === 'qr' ? 'Scan a QR code to pay' :
                  m.id === 'gift_card' ? walletCredit > 0 ? `${formatPrice(walletCredit / 100)} available` : 'Use store credit or a gift card' :
                  m.description || '';
                return (
                  <button
                    key={m.id}
                    className={`checkout-method ${checkoutMethod === m.id ? 'active' : ''}`}
                    onClick={() => setCheckoutMethod(m.id)}
                  >
                    {renderMethodIcon(m.id)}
                    <span className="checkout-method-text">
                      <span className="checkout-method-name">{m.name}</span>
                      <span className="checkout-method-desc">{methodDesc}</span>
                    </span>
                    <span className="checkout-method-radio" aria-hidden="true" />
                  </button>
                );
              })}
            </div>

            {checkoutMethod === 'card' && (
              <label className="checkout-saved-card">
                <input
                  type="checkbox"
                  checked={internationalCard}
                  onChange={(e) => setInternationalCard(e.target.checked)}
                />
                Paying with an international card
                <span className="checkout-fee-note">A processing surcharge may apply.</span>
              </label>
            )}

            {checkoutMethod === 'card' && defaultCard && (
              <label className={`checkout-saved-card ${useSavedCard ? 'active' : ''}`}>
                <input
                  type="checkbox"
                  checked={useSavedCard}
                  onChange={(e) => setUseSavedCard(e.target.checked)}
                />
                Pay instantly with saved card <strong>•••• {defaultCard.last4}</strong> (valid {defaultCard.exp_month}/{defaultCard.exp_year})
              </label>
            )}

            {checkoutMethod === 'gift_card' && (
              <div className="input-group" style={{ marginTop: 12 }}>
                <label className="input-label">Gift Card Code (optional if using store credit)</label>
                <input
                  type="text"
                  className="input"
                  placeholder="TRADE-XXXX-XXXX-XXXX"
                  value={giftCode}
                  onChange={(e) => setGiftCode(e.target.value.toUpperCase())}
                />
              </div>
            )}

            {checkoutError && <p className="checkout-error">{checkoutError}</p>}
          </div>
        )}
      </Modal>

      <Modal isOpen={showOfferModal} onClose={() => setShowOfferModal(false)} title="Make an Offer">
        <div>
          <p className="checkout-price-line">
            Listed at <strong>{formatMoney(selectedItem?.price || 0, selectedItem?.currency)}</strong>
            {isSaleActive(selectedItem) && (
              <> · Now <strong>{formatMoney(selectedItem.salePrice, selectedItem.currency)}</strong></>
            )}
          </p>
          <div className="input-group" style={{ marginTop: 12 }}>
            <label className="input-label">Your offer ({getCurrencySymbol(selectedItem?.currency)})</label>
            <input
              type="number"
              step="0.01"
              min="0.01"
              className="input"
              placeholder="0.00"
              value={offerAmount}
              onChange={(e) => setOfferAmount(e.target.value)}
            />
          </div>
          <div className="input-group" style={{ marginTop: 12 }}>
            <label className="input-label">Message to seller (optional)</label>
            <textarea
              className="input"
              rows={3}
              maxLength={500}
              placeholder="e.g. willing to pay within your budget"
              value={offerMessage}
              onChange={(e) => setOfferMessage(e.target.value)}
            />
          </div>
          <Button
            block
            style={{ marginTop: 16 }}
            onClick={handleMakeOffer}
            disabled={offerBusy || !offerAmount}
          >
            {offerBusy ? 'Sending...' : 'Send Offer'}
          </Button>
          <p className="checkout-sub" style={{ marginTop: 10 }}>
            The seller can accept, decline, or counter your offer. Accepted offers are paid directly via escrow.
          </p>
        </div>
      </Modal>
    </div>
  );
}
