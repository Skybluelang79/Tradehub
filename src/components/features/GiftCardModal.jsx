import { useState, useEffect } from 'react';
import Modal from '../ui/Modal';
import { api } from '../../services/client';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../ui/Toast';
import { payWithCard } from '../../services/paystack';
import {
  formatMoney,
  formatPrice,
  getCurrency,
  getDisplayCurrency,
  isPaystackCurrency,
} from '../../utils/currency';
import './GiftCardModal.css';

const PRESETS = [20, 50, 100, 500, 1000];

function preferredCurrency() {
  const preferred = getDisplayCurrency();
  return isPaystackCurrency(preferred) ? preferred : 'NGN';
}

function CardFace({ brand, side }) {
  const image = side === 'front' ? brand.front_image : brand.back_image;
  const tag = side === 'front' ? 'Front' : 'Back';
  if (image) {
    return (
      <div className="gcm-face">
        <img src={image} alt={side === 'front' ? brand.name : `${brand.name} back`} />
        <span className="gcm-face-tag">{tag}</span>
      </div>
    );
  }
  return (
    <div className="gcm-face gcm-face-fallback">
      <span className="gcm-fallback-name">{side === 'front' ? brand.name : 'Scratch to reveal'}</span>
      <span className="gcm-fallback-sub">{side === 'front' ? 'Gift Card' : 'Code on back'}</span>
      <span className="gcm-face-tag">{tag}</span>
    </div>
  );
}

export default function GiftCardModal({ isOpen, onClose, onPurchased }) {
  const { user, isAuthenticated } = useAuth();
  const { addToast } = useToast();
  const [brands, setBrands] = useState([]);
  const [currencies, setCurrencies] = useState(['NGN']);
  const [selected, setSelected] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [amount, setAmount] = useState('20');
  const [currency, setCurrency] = useState(preferredCurrency);
  const [quote, setQuote] = useState(null);
  const [quoteLoading, setQuoteLoading] = useState(false);
  const [quoteError, setQuoteError] = useState('');
  const [quoteNonce, setQuoteNonce] = useState(0);
  const [buying, setBuying] = useState(false);
  const [success, setSuccess] = useState(null);

  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    api.payments.giftCardMall()
      .then((r) => {
        if (cancelled) return;
        const supported = Array.isArray(r.currencies) && r.currencies.length ? r.currencies : ['NGN'];
        setBrands(r.brands || []);
        setCurrencies(supported);
        setCurrency((current) => {
          const preferred = preferredCurrency();
          if (supported.includes(current)) return current;
          return supported.includes(preferred) ? preferred : r.defaultCurrency || 'NGN';
        });
        setError('');
      })
      .catch(() => {
        if (!cancelled) setError('Could not load gift card brands');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isOpen]);

  useEffect(() => {
    if (!isOpen || !selected?.sellable || !PRESETS.includes(Number(amount))) {
      setQuote(null);
      setQuoteError('');
      setQuoteLoading(false);
      return;
    }
    let cancelled = false;
    setQuoteLoading(true);
    setQuoteError('');
    api.payments.giftCardQuote({ amountCents: Math.round(Number(amount) * 100), currency })
      .then((r) => {
        if (!cancelled) setQuote(r);
      })
      .catch((err) => {
        if (!cancelled) {
          setQuote(null);
          setQuoteError(err?.message || 'Could not load quote. Please try again.');
        }
      })
      .finally(() => {
        if (!cancelled) setQuoteLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isOpen, selected, amount, currency, quoteNonce]);

  const handleClose = () => {
    setSelected(null);
    setSuccess(null);
    setQuote(null);
    setQuoteError('');
    setQuoteLoading(false);
    setBuying(false);
    setAmount('20');
    onClose();
  };

  const openBrand = (brand) => {
    setSelected(brand);
    setSuccess(null);
    setQuote(null);
    setQuoteError('');
    setQuoteLoading(false);
    setAmount('20');
  };

  const handleBuy = async () => {
    const value = Number(amount);
    if (!PRESETS.includes(value)) {
      addToast(`Choose one of ${PRESETS.map((preset) => formatMoney(preset, 'USD')).join(', ')}`, 'error');
      return;
    }
    if (!isAuthenticated) {
      window.dispatchEvent(new CustomEvent('openAuthModal', { detail: 'login' }));
      return;
    }
    const amountCents = Math.round(value * 100);
    setBuying(true);
    try {
      const res = await api.payments.purchaseGiftCard({ brandId: selected.id, amountCents, currency });
      const chargeAmountMinor = res.chargeAmountMinor ?? quote?.chargeAmountMinor;
      const creditCurrency = res.creditCurrency || quote?.creditCurrency || 'NGN';
      if (res.paid) {
        setSuccess({
          creditCents: res.creditCents ?? quote?.creditCents,
          creditCurrency,
          chargeAmountMinor,
          chargeCurrency: res.currency,
          demo: !!res.demo,
        });
        addToast(`${formatPrice((res.creditCents ?? 0) / 100, creditCurrency)} added to your store credit`, 'success');
        onPurchased?.();
        setBuying(false);
        return;
      }
      payWithCard({
        publicKey: res.publicKey,
        email: user?.email,
        amountCents: chargeAmountMinor,
        currency: res.currency,
        reference: res.reference,
        accessCode: res.accessCode,
        channels: ['card'],
        onSuccess: async (reference) => {
          try {
            const verified = await api.payments.verifyGiftCardPurchase(reference);
            setSuccess({
              creditCents: verified.card?.original_cents ?? res.creditCents,
              creditCurrency,
              chargeAmountMinor,
              chargeCurrency: res.currency,
              demo: false,
            });
            addToast('Gift card purchase complete', 'success');
            onPurchased?.();
          } catch (err) {
            addToast(err.message || 'Could not verify the payment', 'error');
          } finally {
            setBuying(false);
          }
        },
        onClose: () => setBuying(false),
        onError: (err) => {
          addToast(err.message || 'Payment failed', 'error');
          setBuying(false);
        },
      });
    } catch (err) {
      addToast(err.message || 'Could not start the purchase', 'error');
      setBuying(false);
    }
  };

  return (
    <Modal isOpen={isOpen} onClose={handleClose} title="Gift Cards">
      {loading ? (
        <div className="gcm-state">Loading brands...</div>
      ) : error ? (
        <div className="gcm-state gcm-state-error">{error}</div>
      ) : brands.length === 0 ? (
        <div className="gcm-state">No gift card brands available right now.</div>
      ) : selected ? (
        <div className="gcm-detail">
          <button type="button" className="gcm-back" onClick={() => setSelected(null)}>
            ← Gift cards
          </button>
          <div className="gcm-preview">
            <CardFace brand={selected} side="front" />
            <CardFace brand={selected} side="back" />
          </div>
          <p className="gcm-description">
            {selected.description || `${selected.name} gift cards are redeemable for store credit.`}
          </p>
          {success ? (
            <div className="gcm-success">
              <strong>
                {formatPrice((success.creditCents || 0) / 100, success.creditCurrency || 'NGN')} added to your store credit
              </strong>
              <span>
                Charged {formatMoney((success.chargeAmountMinor || 0) / 100, success.chargeCurrency || currency)}
                {success.demo ? ' (demo payment)' : ''}
              </span>
              <button type="button" className="btn-primary" onClick={handleClose}>Done</button>
            </div>
          ) : selected.sellable ? (
            <div className="gcm-buy">
              <h4>TradeHub Gift Card</h4>
              <p>Choose a USD value. We convert it at the current TradeHub FX rate and add the equivalent store credit instantly.</p>
              <div className="gcm-presets">
                {PRESETS.map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    className={`gcm-preset ${Number(amount) === preset ? 'active' : ''}`}
                    onClick={() => setAmount(String(preset))}
                  >
                    {formatMoney(preset, 'USD')}
                  </button>
                ))}
              </div>
              {currencies.length > 1 && (
                <label className="gcm-currency-row" htmlFor="gift-card-currency">
                  <span>Pay with</span>
                  <select
                    id="gift-card-currency"
                    value={currency}
                    onChange={(event) => setCurrency(event.target.value)}
                  >
                    {currencies.map((code) => (
                      <option key={code} value={code}>
                        {getCurrency(code)?.name || code} ({code})
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {quote && (
                <div className="gcm-quote">
                  <div>
                    <strong>You pay {formatMoney(quote.chargeAmountMinor / 100, quote.currency)}</strong>
                    <span>{formatPrice(quote.creditCents / 100, quote.creditCurrency)} store credit</span>
                  </div>
                  {quote.fxSpreadCents > 0 && (
                    <small>Includes {formatMoney(quote.fxSpreadCents / 100, quote.currency)} FX spread</small>
                  )}
                  {quote.requestedCurrency !== quote.currency && (
                    <small>Charged in {quote.currency}; {quote.requestedCurrency} is settled at the NGN equivalent.</small>
                  )}
                </div>
              )}
              {quoteError && (
                <p className="gcm-state gcm-state-error" style={{ padding: 0 }}>
                  {quoteError}{' '}
                  <button type="button" className="gcm-back" style={{ margin: 0, padding: 0 }} onClick={() => setQuoteNonce((n) => n + 1)}>Retry</button>
                </p>
              )}
              <button
                type="button"
                className="btn-primary gcm-buy-btn"
                disabled={buying || !quote || quoteLoading}
                onClick={handleBuy}
              >
                {buying ? 'Processing...' : quote ? `Buy for ${formatMoney(quote.chargeAmountMinor / 100, quote.currency)}` : quoteLoading ? 'Loading quote...' : 'Quote unavailable'}
              </button>
            </div>
          ) : (
            <p className="gcm-hint">
              This card is catalog-only right now. You can redeem cards you already own from Payments.
            </p>
          )}
        </div>
      ) : (
        <div className="gcm-grid">
          {brands.map((brand) => (
            <button key={brand.id} type="button" className="gcm-card" onClick={() => openBrand(brand)}>
              <span className="gcm-card-frame">
                {brand.front_image ? (
                  <img src={brand.front_image} alt={brand.name} className="gcm-card-img" />
                ) : (
                  <span className="gcm-face gcm-face-fallback gcm-frame-fallback">
                    <span className="gcm-fallback-name">{brand.name}</span>
                    <span className="gcm-fallback-sub">Gift Card</span>
                  </span>
                )}
                {brand.sellable ? <span className="gcm-buy-tag">Buy</span> : null}
              </span>
              <span className="gcm-card-meta">
                <span className="gcm-card-name">{brand.name}</span>
                <span className="gcm-cat">{brand.category}</span>
              </span>
            </button>
          ))}
        </div>
      )}
    </Modal>
  );
}
