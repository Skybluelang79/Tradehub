import { useState, useEffect, useRef } from 'react';
import { Header } from '../components/layout';
import { useApp } from '../context';
import { useAuth } from '../context/AuthContext';
import { useToast } from '../components/ui/Toast';
import { BankTransferPanel, ShippingAddressSelect } from '../components/features';
import { payWithCard } from '../services/paystack';
import api from '../services/client';
import { formatPrice } from '../utils/helpers';
import '../components/layout/Header.css';
import './Cart.css';

export default function Cart({ onClose }) {
  const { cart, items, refreshCart, setSelectedItem, setActiveTab } = useApp();
  const { isAuthenticated, user: authUser } = useAuth();
  const { addToast } = useToast();

  const [method, setMethod] = useState('card');
  const [fulfillmentMethod, setFulfillmentMethod] = useState('shipping');
  const [availableMethods, setAvailableMethods] = useState(null);
  const [promoCode, setPromoCode] = useState('');
  const [giftCode, setGiftCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState(false);
  const [bankIntent, setBankIntent] = useState(null);
  const [savedMethods, setSavedMethods] = useState([]);
  const [useSavedCard, setUseSavedCard] = useState(false);
  const [shippingAddressId, setShippingAddressId] = useState('');
  const [completedOrderId, setCompletedOrderId] = useState('');
  const [quote, setQuote] = useState(null);
  const [quoteBusy, setQuoteBusy] = useState(false);
  const checkoutKeyRef = useRef(null);

  useEffect(() => {
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    refreshCart();
    api.payments.methods().then((r) => setSavedMethods(r.methods || [])).catch(() => {});
    api.payments.options()
      .then((r) => {
        const methods = (r.methods || []).filter((m) => m.enabled !== false);
        setAvailableMethods(methods);
        if (methods.length) {
          const preferred = ['card', 'bank_transfer', 'paystack_bank', 'bank', 'ussd', 'mobile_money', 'qr', 'gift_card'].filter((id) => methods.some((m) => m.id === id));
          if (preferred.length) setMethod(preferred[0]);
        }
      })
      .catch(() => {});
  }, [isAuthenticated, refreshCart]);

  useEffect(() => {
    if (!isAuthenticated || !cart.length) { setQuote(null); return; }
    let cancelled = false;
    const timer = setTimeout(async () => {
      setQuoteBusy(true);
      try {
        const payload = {
          method: method === 'gift_card' ? 'card' : method,
          fulfillmentMethod,
        };
        if (shippingAddressId) payload.shippingAddressId = shippingAddressId;
        if (method === 'gift_card' && giftCode.trim()) payload.giftCardCode = giftCode.trim();
        if (promoCode.trim()) payload.promoCode = promoCode.trim();
        const res = await api.payments.cart.quote(payload);
        if (!cancelled) setQuote(res.quote || null);
      } catch {
        if (!cancelled) setQuote(null);
      } finally {
        if (!cancelled) setQuoteBusy(false);
      }
    }, 250);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [isAuthenticated, cart, method, fulfillmentMethod, shippingAddressId, promoCode, giftCode]);

  useEffect(() => {
    checkoutKeyRef.current = null;
  }, [method, fulfillmentMethod, shippingAddressId, useSavedCard, defaultCard?.id, promoCode, giftCode]);

  const subtotalCents = cart.reduce((s, it) => s + Math.round((it.sale_price || it.price) * it.quantity * 100), 0);
  const itemCount = cart.reduce((s, it) => s + it.quantity, 0);
  const defaultCard = savedMethods.find((m) => m.is_default) || savedMethods[0];
  const pickupAvailable = cart.length > 0 && cart.every((item) =>
    item.pickup_available !== false && item.pickupAvailable !== false
  );

  useEffect(() => {
    if (!pickupAvailable && fulfillmentMethod === 'pickup') setFulfillmentMethod('shipping');
  }, [pickupAvailable, fulfillmentMethod]);

  const handleOpenItem = (itemId) => {
    const item = items.find((i) => i.id === itemId);
    if (item) {
      setSelectedItem(item);
      if (onClose) onClose();
    }
  };

  const changeQuantity = async (itemId, quantity) => {
    if (quantity < 1) return;
    try {
      await api.payments.cart.update(itemId, quantity);
      await refreshCart();
    } catch (err) {
      addToast(err.message || 'Could not update quantity', 'error');
    }
  };

  const removeItem = async (itemId) => {
    try {
      await api.payments.cart.remove(itemId);
      await refreshCart();
    } catch (err) {
      addToast(err.message || 'Could not remove item', 'error');
    }
  };

  const clearCart = async () => {
    try {
      await api.payments.cart.clear();
      await refreshCart();
    } catch (err) {
      addToast(err.message || 'Could not clear cart', 'error');
    }
  };

  const handleCheckout = async () => {
    if (!cart.length) return;
    if (fulfillmentMethod === 'shipping' && !shippingAddressId) {
      setError('Add a shipping address before checking out.');
      return;
    }
    setBusy(true);
    setError('');
    setSuccess(false);
    setBankIntent(null);
    const checkoutKey = checkoutKeyRef.current || api.newCheckoutKey();
    checkoutKeyRef.current = checkoutKey;
    try {
      const payload = {
        method: method === 'gift_card' ? 'card' : method,
        fulfillmentMethod,
        shippingAddressId,
      };
      if (useSavedCard && defaultCard) payload.paymentMethodId = defaultCard.id;
      if (method === 'gift_card' && giftCode.trim()) payload.giftCardCode = giftCode.trim();
      if (promoCode.trim()) payload.promoCode = promoCode.trim();

      const res = await api.payments.cart.checkout(payload, checkoutKey);

      if (res.paid || res.demo) {
        setCompletedOrderId(res.orderId || '');
        setSuccess(true);
        setBusy(false);
        checkoutKeyRef.current = null;
        await refreshCart();
        addToast('Purchase complete! Payment is held in escrow.', 'success');
        return;
      }

      // In-app bank transfer: no popup, we show the account number instead and
      // let the webhook confirm it.
      if (res.bankTransfer) {
        setBankIntent({ reference: res.reference, bankTransfer: res.bankTransfer, orderId: res.orderId });
        setBusy(false);
        return;
      }

      await payWithCard({
        publicKey: res.publicKey,
        email: authUser?.email || '',
        amountCents: res.chargeCents || res.totalCents,
        currency: res.currency,
        reference: res.reference,
        accessCode: res.accessCode,
        channels: res.channels,
        authorizationUrl: res.authorizationUrl,
        onSuccess: async () => {
          await api.payments.verify(res.reference);
          setCompletedOrderId(res.orderId || '');
          setSuccess(true);
          setBusy(false);
          checkoutKeyRef.current = null;
          await refreshCart();
          addToast('Purchase complete! Payment is held in escrow.', 'success');
        },
        onClose: () => {
          addToast('Payment cancelled. Your cart is still saved.', 'info');
          setBusy(false);
        },
        onError: (err) => {
          setError(err.message || 'Payment failed');
          setBusy(false);
        },
      });
    } catch (err) {
      setError(err.message || 'Payment failed');
      setBusy(false);
    }
  };

  const methodLabel = (id) => {
    switch (id) {
      case 'card':
        return 'Card';
      case 'bank_transfer':
        return 'Bank Transfer';
      case 'bank':
      case 'paystack_bank':
        return 'Paystack Bank';
      case 'ussd':
        return 'USSD';
      case 'mobile_money':
        return 'Mobile Money';
      case 'qr':
        return 'QR Code';
      case 'gift_card':
        return 'Gift Card / Store Credit';
      default:
        return id;
    }
  };

  return (
    <div className="cart-page">
      <Header
        title="Cart"
        leftComponent={
          onClose && (
            <button className="header-btn" onClick={onClose}>
              <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <line x1="19" y1="12" x2="5" y2="12" />
                <polyline points="12 19 5 12 12 5" />
              </svg>
            </button>
          )
        }
      />

      <div className="cart-content">
        {success && (
          <div className="cart-success">
            <div className="cart-success-icon">✓</div>
            <h3>Order placed!</h3>
            <p>Your payment is being processed and will be held in escrow until you confirm receipt.</p>
            {completedOrderId && (
              <p className="cart-order-ref">Order #{completedOrderId.slice(0, 8).toUpperCase()}</p>
            )}
            <div className="cart-success-actions">
              <button className="cart-btn-primary" onClick={() => { if (onClose) onClose(); setActiveTab('home'); }}>Continue Browsing</button>
              <button className="cart-btn-secondary" onClick={() => { if (onClose) onClose(); setActiveTab('payments'); }}>View Purchases</button>
            </div>
          </div>
        )}

        {!success && cart.length === 0 && (
          <div className="empty-cart">
            <div className="empty-icon">
              <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
                <circle cx="9" cy="21" r="1" />
                <circle cx="20" cy="21" r="1" />
                <path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6" />
              </svg>
            </div>
            <h3>Your cart is empty</h3>
            <p>Add items you want to buy and check out here</p>
            <button className="browse-btn" onClick={() => { if (onClose) onClose(); setActiveTab('home'); }}>
              Start Browsing
            </button>
          </div>
        )}

        {!success && cart.length > 0 && (
          <>
            <div className="cart-count">
              {itemCount} {itemCount === 1 ? 'item' : 'items'} in your cart
              <button className="cart-clear-btn" onClick={() => { if (window.confirm('Remove all items from your cart?')) clearCart(); }}>
                Clear
              </button>
            </div>
            <div className="cart-items">
              {cart.map((item) => (
                <div className="cart-line" key={item.item_id} onClick={() => handleOpenItem(item.item_id)}>
                  <div className="cart-line-image" onClick={(e) => e.stopPropagation()}>
                    {item.image ? (
                      <img src={item.image} alt={item.title} />
                    ) : (
                      <div className="cart-line-placeholder">No image</div>
                    )}
                  </div>
                  <div className="cart-line-info">
                    <div className="cart-line-top">
                      <h3 className="cart-line-title">{item.title}</h3>
                      <button
                        className="cart-line-remove"
                        onClick={(e) => { e.stopPropagation(); removeItem(item.item_id); }}
                        title="Remove"
                      >
                        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                          <line x1="18" y1="6" x2="6" y2="18" />
                          <line x1="6" y1="6" x2="18" y2="18" />
                        </svg>
                      </button>
                    </div>
                    <p className="cart-line-seller">by {item.seller_name || 'Unknown seller'}</p>
                    <div className="cart-line-bottom">
                      <span className="cart-line-price">{formatPrice((item.sale_price || item.price) * item.quantity)}</span>
                      <div className="cart-qty-stepper" onClick={(e) => e.stopPropagation()}>
                        <button onClick={() => changeQuantity(item.item_id, item.quantity - 1)} disabled={busy}>−</button>
                        <span>{item.quantity}</span>
                        <button onClick={() => changeQuantity(item.item_id, item.quantity + 1)} disabled={busy}>+</button>
                      </div>
                    </div>
                  </div>
                </div>
              ))}
            </div>

            <div className="cart-summary">
              <div className="cart-summary-row">
                <span>Subtotal</span>
                <span>{formatPrice((quote?.subtotalCents ?? subtotalCents) / 100)}</span>
              </div>
              {quote?.shippingCents > 0 && (
                <div className="cart-summary-row"><span>Shipping</span><span>{formatPrice(quote.shippingCents / 100)}</span></div>
              )}
              {quote?.taxCents > 0 && (
                <div className="cart-summary-row"><span>Tax</span><span>{formatPrice(quote.taxCents / 100)}</span></div>
              )}
              {quote?.fxSpreadCents > 0 && (
                <div className="cart-summary-row"><span>FX conversion spread</span><span>{formatPrice(quote.fxSpreadCents / 100)}</span></div>
              )}
              {quote?.processingFeeCents > 0 && (
                <div className="cart-summary-row"><span>Payment processing</span><span>{formatPrice(quote.processingFeeCents / 100)}</span></div>
              )}
              {quote?.surchargeCents > 0 && (
                <div className="cart-summary-row"><span>International card surcharge</span><span>{formatPrice(quote.surchargeCents / 100)}</span></div>
              )}
              {quote?.discountCents > 0 && (
                <div className="cart-summary-row"><span>Discount</span><span>-{formatPrice(quote.discountCents / 100)}</span></div>
              )}
              {quote?.creditCents > 0 && (
                <div className="cart-summary-row"><span>Store credit / gift card</span><span>-{formatPrice(quote.creditCents / 100)}</span></div>
              )}
              <div className="cart-summary-row cart-summary-total">
                <span>Total</span>
                <span>{formatPrice((quote?.totalCents ?? subtotalCents) / 100)}</span>
              </div>
              {quote?.feeNote && <p className="cart-fee-note">{quote.feeNote}</p>}
              {quoteBusy && <p className="cart-fee-note">Updating total…</p>}

              <div className="cart-methods">
                <button
                  type="button"
                  className={`cart-method ${fulfillmentMethod === 'shipping' ? 'active' : ''}`}
                  onClick={() => setFulfillmentMethod('shipping')}
                  disabled={busy}
                >
                  Shipping
                </button>
                <button
                  type="button"
                  className={`cart-method ${fulfillmentMethod === 'pickup' ? 'active' : ''}`}
                  onClick={() => setFulfillmentMethod('pickup')}
                  disabled={busy || !pickupAvailable}
                >
                  Local pickup
                </button>
              </div>

              {fulfillmentMethod === 'shipping' ? (
                <ShippingAddressSelect
                  value={shippingAddressId}
                  onChange={setShippingAddressId}
                  disabled={busy}
                />
              ) : (
                <p className="cart-fulfillment-note">Arrange pickup details with the seller after checkout.</p>
              )}

              <div className="cart-codes">
                <input
                  className="input"
                  placeholder="Promo code (optional)"
                  value={promoCode}
                  onChange={(e) => setPromoCode(e.target.value)}
                />
                <input
                  className="input"
                  placeholder="Gift card code (optional)"
                  value={giftCode}
                  onChange={(e) => setGiftCode(e.target.value)}
                />
              </div>

              {availableMethods && availableMethods.length > 1 && (
                <div className="cart-methods">
                  {availableMethods.map((m) => (
                    <button
                      key={m.id}
                      className={`cart-method ${method === m.id ? 'active' : ''}`}
                      onClick={() => setMethod(m.id)}
                    >
                      {methodLabel(m.id)}
                    </button>
                  ))}
                </div>
              )}

              {method === 'card' && defaultCard && (
                <label className="saved-card-opt">
                  <input
                    type="checkbox"
                    checked={useSavedCard}
                    onChange={(e) => setUseSavedCard(e.target.checked)}
                  />
                  Pay instantly with saved card <strong>•••• {defaultCard.last4}</strong> (valid {defaultCard.exp_month}/{defaultCard.exp_year})
                </label>
              )}

              {error && <p className="cart-error">{error}</p>}

              {bankIntent ? (
                <>
                  <BankTransferPanel
                    reference={bankIntent.reference}
                    details={bankIntent.bankTransfer}
                    onPaid={async () => {
                      setSuccess(true);
                      await refreshCart();
                    }}
                  />
                  <button
                    className="cart-btn-secondary"
                    onClick={() => setBankIntent(null)}
                  >
                    Choose another method
                  </button>
                </>
              ) : (
                <button
                  className="cart-checkout-btn"
                  onClick={handleCheckout}
                  disabled={busy}
                >
                  {busy ? 'Processing...' : `Checkout - ${formatPrice((quote?.chargeCents ?? quote?.totalCents ?? subtotalCents) / 100)}`}
                </button>
              )}
              <p className="cart-escrow-note">Payments are held in escrow until you confirm you received your item.</p>
            </div>
          </>
        )}
      </div>
    </div>
  );
}