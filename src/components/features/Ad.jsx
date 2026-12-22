import { useState, useEffect, useCallback } from 'react';
import { useApp } from '../../context';
import { useToast } from '../ui/Toast';
import { api } from '../../services/client';
import { storage } from '../../services/storage';
import './Ad.css';

const DISMISS_KEYS = {
  banner: 'tradehub_ad_banner_dismissed',
  card: 'tradehub_ad_card_dismissed',
  push: 'tradehub_ad_push_dismissed',
  brand: 'tradehub_ad_brand_dismissed',
};

const DISMISS_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const ADSENSE_CLIENT = import.meta.env.VITE_ADSENSE_CLIENT || '';
const ADSENSE_BANNER_SLOT = import.meta.env.VITE_ADSENSE_BANNER_SLOT || '';

function AdSenseUnit({ client, slot, format = 'auto' }) {
  useEffect(() => {
    if (!client || !slot) return;
    const src = `https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=${encodeURIComponent(client)}`;
    if (!document.querySelector(`script[src="${src}"]`)) {
      const script = document.createElement('script');
      script.src = src;
      script.async = true;
      script.crossOrigin = 'anonymous';
      document.head.appendChild(script);
    }
    try {
      (window.adsbygoogle = window.adsbygoogle || []).push({});
    } catch {}
  }, [client, slot]);

  return (
    <ins
      className="adsbygoogle"
      style={{ display: 'block' }}
      data-ad-client={client}
      data-ad-slot={slot}
      data-ad-format={format}
      data-full-width-responsive="true"
    />
  );
}

function usePersistentDismissal(key) {
  const [dismissed, setDismissed] = useState(() => {
    const until = storage.get(key, 0);
    return typeof until === 'number' && until > Date.now();
  });

  const dismiss = useCallback(() => {
    setDismissed(true);
    storage.set(key, Date.now() + DISMISS_TTL_MS);
  }, [key]);

  return [dismissed, dismiss];
}

function useAdNavigation() {
  const { setFilters, setActiveTab, filters, currentUserId } = useApp();
  const { addToast } = useToast();

  const goHome = (category) => {
    setFilters({ ...filters, search: '', category: category || '' });
    setActiveTab('home');
    setTimeout(() => {
      const el = document.querySelector('.items-grid');
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 150);
  };

  const goToAdd = () => setActiveTab('add');
  const goToPayments = () => setActiveTab('payments');

  const goSafeTrading = () => {
    const el = document.querySelector('.safe-trading');
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  };

  const inviteFriend = async () => {
    let url = 'https://tradehub-app-928.netlify.app';
    let text = 'Join me on TradeHub to buy and sell near you!';
    if (currentUserId) {
      try {
        const res = await api.referrals.code();
        if (res && res.code) {
          url = `https://tradehub-app-928.netlify.app/?ref=${res.code}`;
          text = `Join me on TradeHub and we both get ₦1,000 credit! Use my code: ${res.code}`;
        }
      } catch {}
    }
    if (navigator.share) {
      navigator.share({ title: 'TradeHub', text, url }).catch(() => {});
    } else {
      navigator.clipboard?.writeText(`${text} ${url}`)
        .then(() => addToast('Referral link copied', 'success'))
        .catch(() => addToast('Could not copy link', 'error'));
    }
  };

  return { goHome, goToAdd, goToPayments, goSafeTrading, inviteFriend };
}

const banners = [
  {
    isPromo: true,
    images: [],
    title: 'TradeHub',
    desc: 'Buy, sell & trade near you — protected by escrow.',
    cta: 'Explore Near You',
    category: '',
  },
  {
    images: [
      'https://images.unsplash.com/photo-1556742049-0cfed4f6a45d?w=800',
      'https://images.unsplash.com/photo-1607082348824-0a96f2a4b9da?w=800',
      'https://images.unsplash.com/photo-1512453979798-5ea266f8880c?w=800',
    ],
    title: 'Upgrade Your Tech Today!',
    desc: 'Get 20% off on all electronics',
    cta: 'Shop Now',
    category: 'electronics',
  },
  {
    images: [
      'https://images.unsplash.com/photo-1491553895911-0055eca6402d?w=800',
      'https://images.unsplash.com/photo-1549298916-b41d501d3772?w=800',
      'https://images.unsplash.com/photo-1460353581641-37baddab0fa2?w=800',
    ],
    title: 'Streetwear Drop',
    desc: 'Limited edition sneakers — up to 40% off',
    cta: 'Explore',
    category: 'fashion',
  },
  {
    images: ['/images/coca-cola-banner.jpg'],
    title: 'Coca-Cola',
    desc: 'Open Happiness. Taste the Magic.',
    cta: 'Explore',
    category: '',
  },
];

const pushes = [
  { title: 'Go Gold', desc: 'Unlock featured slots for $11.99/month', btn: 'Upgrade', action: 'upgrade' },
  { title: 'List for Free!', desc: 'Up to 30 active listings on the Free plan', btn: 'Start Selling', action: 'add' },
  { title: 'Safe Trading', desc: 'Escrow protection for every transaction', btn: 'Learn More', action: 'learn' },
  { title: 'Refer a Friend', desc: 'Earn ₦1,000 credit for each referral', btn: 'Invite', action: 'invite' },
];

export function AdBanner({ className = '' }) {
  if (ADSENSE_CLIENT && ADSENSE_BANNER_SLOT) {
    return <AdSenseBanner className={className} />;
  }
  return <PromoBanner className={className} />;
}

function AdSenseBanner({ className = '' }) {
  return (
    <div className={`ad-banner ad-banner-adsense ${className}`}>
      <AdSenseUnit client={ADSENSE_CLIENT} slot={ADSENSE_BANNER_SLOT} />
    </div>
  );
}

function PromoBanner({ className = '' }) {
  const [current, setCurrent] = useState(0);
  const [dismissed, dismiss] = usePersistentDismissal(DISMISS_KEYS.banner);
  const { goHome } = useAdNavigation();

  useEffect(() => {
    const timer = setInterval(() => {
      setCurrent((prev) => (prev + 1) % banners.length);
    }, 6000);
    return () => clearInterval(timer);
  }, []);

  if (dismissed) return null;

  const banner = banners[current];

  return (
    <div className={`ad-banner ${className}`}>
      <button className="ad-dismiss" onClick={dismiss}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <line x1="18" y1="6" x2="6" y2="18" />
          <line x1="6" y1="6" x2="18" y2="18" />
        </svg>
      </button>
      <div className="ad-content">
        {banner.isPromo ? (
          <div className="thb-stage" aria-hidden="true">
            <div className="thb-orb" />
            <div className="thb-ring" />
            <div className="thb-cards">
              <div className="thb-card thb-card-back" />
              <div className="thb-card thb-card-mid" />
              <div className="thb-card thb-card-front">
                <span className="thb-card-img" />
                <span className="thb-card-meta">
                  <span className="thb-card-title">Just Listed</span>
                  <span className="thb-card-price">₦149,000</span>
                </span>
              </div>
            </div>
            <span className="thb-coin thb-coin-1">₦</span>
            <span className="thb-coin thb-coin-2">%</span>
          </div>
        ) : (
          <img src={banner.images[0]} alt="Advertisement" className="ad-image" />
        )}
        <div className="ad-overlay">
          <span className="ad-label">Sponsored</span>
          <h4 className="ad-title">{banner.title}</h4>
          <p className="ad-description">{banner.desc}</p>
          <button className="ad-cta" onClick={() => goHome(banner.category)}>{banner.cta}</button>
        </div>
      </div>
      <div className="ad-dots">
        {banners.map((_, index) => (
          <button
            key={index}
            className={`ad-dot ${index === current ? 'active' : ''}`}
            onClick={() => setCurrent(index)}
          />
        ))}
      </div>
    </div>
  );
}

const cardIcons = {
  star: (
    <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" />
  ),
  clock: (
    <>
      <circle cx="12" cy="12" r="9" />
      <polyline points="12 7 12 12 15.5 14" />
    </>
  ),
  package: (
    <>
      <path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" />
      <polyline points="3.27 6.96 12 12.01 20.73 6.96" />
      <line x1="12" y1="22.08" x2="12" y2="12" />
    </>
  ),
};

export function AdCard({ title, subtitle, className = '' }) {
  const [dismissed, dismiss] = usePersistentDismissal(DISMISS_KEYS.card);
  const [card] = useState(() => {
    const cards = [
      { title: 'Featured Deal', subtitle: 'Limited time offer', icon: 'star', category: '' },
      { title: 'Flash Sale', subtitle: 'Prices dropping fast! ⚡', icon: 'clock', category: 'gaming' },
      { title: 'New Arrivals', subtitle: 'Fresh inventory daily', icon: 'package', category: '' },
    ];
    return cards[Math.floor(Math.random() * cards.length)];
  });
  const { goHome } = useAdNavigation();

  if (dismissed) return null;

  return (
    <div className={`ad-card ${className}`}>
      <button className="ad-card-dismiss" onClick={dismiss}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <line x1="18" y1="6" x2="6" y2="18" />
          <line x1="6" y1="6" x2="18" y2="18" />
        </svg>
      </button>
      <div className="ad-card-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          {cardIcons[card.icon] || cardIcons.star}
        </svg>
      </div>
      <h4 className="ad-card-title">{title || card.title}</h4>
      <p className="ad-card-subtitle">{subtitle || card.subtitle}</p>
      <button className="ad-card-btn" onClick={() => goHome(card.category)}>Learn More</button>
      <span className="ad-card-sponsored">Sponsored</span>
    </div>
  );
}

export function AdInline({ className = '', text = 'Promoted Content' }) {
  return (
    <div className={`ad-inline ${className}`}>
      <span className="ad-inline-badge">Ad</span>
      <span className="ad-inline-text">{text}</span>
    </div>
  );
}

export function AdPush({ className = '' }) {
  const [dismissed, dismiss] = usePersistentDismissal(DISMISS_KEYS.push);
  const [push] = useState(() => pushes[Math.floor(Math.random() * pushes.length)]);
  const { goHome, goToAdd, goToPayments, goSafeTrading, inviteFriend } = useAdNavigation();

  if (dismissed) return null;

  const runAction = () => {
    switch (push.action) {
      case 'upgrade': goToPayments(); break;
      case 'add': goToAdd(); break;
      case 'invite': inviteFriend(); break;
      case 'learn': goSafeTrading(); break;
      default: goHome('');
    }
  };

  return (
    <div className={`ad-push ${className}`}>
      <button className="ad-push-dismiss" onClick={dismiss}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <line x1="18" y1="6" x2="6" y2="18" />
          <line x1="6" y1="6" x2="18" y2="18" />
        </svg>
      </button>
      <div className="ad-push-content">
        <div className="ad-push-icon">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" />
          </svg>
        </div>
        <div className="ad-push-text">
          <strong>{push.title}</strong>
          <span>{push.desc}</span>
        </div>
        <button className="ad-push-btn" onClick={runAction}>{push.btn}</button>
      </div>
    </div>
  );
}

const brandAds = [
  {
    brand: 'Apple',
    tagline: 'iPhone 18 Pro Max. The most advanced iPhone ever.',
    offer: 'Up to ₦650,000 trade-in with any iPhone',
    category: 'electronics',
    gradient: 'linear-gradient(135deg, #1a1a2e 0%, #2d2d44 40%, #0a0a14 100%)',
    accentColor: '#007AFF',
    logoSvg: (
      <svg viewBox="0 0 24 24" fill="currentColor" width="32" height="32">
        <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.8-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M13 3.5c.73-.83 1.94-1.46 2.94-1.5.13 1.17-.34 2.35-1.04 3.19-.69.85-1.83 1.51-2.95 1.42-.15-1.15.41-2.35 1.05-3.11z" />
      </svg>
    ),
    image: '/images/iphone-18-back.jpg',
  },
  {
    brand: 'Samsung',
    tagline: 'Galaxy S26 Ultra. The next era of mobile AI.',
    offer: 'Free Galaxy Watch with pre-order',
    category: 'electronics',
    gradient: 'linear-gradient(135deg, #0c0c1d 0%, #1a1a3e 40%, #0d0d2b 100%)',
    accentColor: '#1428A0',
    logoSvg: (
      <svg viewBox="0 0 24 24" fill="currentColor" width="32" height="32">
        <path d="M3.609 1.814L13.792 12l-6.102 6.125a.86.86 0 0 0 0 1.214.86.86 0 0 0 1.214 0L15.61 12.63a.86.86 0 0 0 0-1.214L8.72.593a.86.86 0 0 0-1.214 0 .86.86 0 0 0-.021 1.221zM20.391 1.814a.86.86 0 0 0-1.214 0l-6.89 10.417 6.102 6.125a.86.86 0 0 0 1.214 0 .86.86 0 0 0 0-1.214l-6.102-6.125 6.89-10.417a.86.86 0 0 0 .004-1.221z" />
      </svg>
    ),
    image: 'https://images.unsplash.com/photo-1610945415295-d9bbf067e59c?w=800&q=80',
  },
  {
    brand: 'Nike',
    tagline: 'Nike Precision 6. Stable support with cushioned comfort.',
    offer: 'Lightweight, breathable and slip-resistant',
    category: 'fashion',
    gradient: 'linear-gradient(135deg, #111 0%, #1a1a1a 40%, #0a0a0a 100%)',
    accentColor: '#FA5400',
    logoSvg: (
      <svg viewBox="0 0 24 24" fill="currentColor" width="32" height="32">
        <path d="M21.527 7.108c-.282-.52-1.002-.825-1.98-.825-1.08 0-2.552.46-4.372 1.357-1.82.898-3.537 1.918-5.154 3.062C8.4 11.85 7.08 12.854 6.058 13.718c-.51.433-.955.833-1.33 1.198-.376.366-.67.693-.887.984-.109.146-.206.283-.292.41l-.074.106-.006.008a.364.364 0 0 0-.087.27l.003.027v.033l.001.031v.027l-.002.025-.003.028-.005.033-.012.043-.02.056-.032.072-.044.08-.056.08-.062.072-.06.056-.003.004.55 1.264.012-.027.065-.133.072-.127.082-.116.09-.1.094-.082.064-.045.057-.025.052-.005h.008l.05.007.045.014.043.02.038.026.033.03.026.032.02.034.012.033.005.031v.012l-.002.035-.01.034-.02.033-.028.03-.035.026-.038.02-.043.013-.043.007-.045-.001-.042-.01-.04-.017-.035-.025-.033-.03-.028-.034-.023-.037-.015-.037-.009-.035v-.034l.006-.04.014-.035.024-.032.03-.028.037-.023.04-.018.043-.012.043-.005.044.003.043.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035-.001.035-.01.036-.016.034-.025.032-.03.028-.038.023-.04.017-.043.01-.044.004-.044-.003-.04-.01-.038-.018-.034-.026-.028-.034-.023-.037-.014-.038-.008-.036v-.035l.006-.039.014-.035.023-.032.03-.028.038-.023.04-.018.043-.012.043-.005.044.003.042.01.04.018.036.025.03.033.025.038.016.037.009.035.003.035-.001.035-.01.035-.016.034-.025.03-.03.027-.038.024-.04.017-.043.01-.043.004-.044-.003-.042-.01-.038-.018-.034-.026-.028-.034-.023-.037-.014-.037-.008-.036v-.034l.005-.04.014-.034.024-.033.03-.027.038-.024.04-.017.043-.013.043-.004.044.003.043.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035v-.011l.003-.033.01-.035.018-.033.027-.03.034-.026.04-.02.043-.013.044-.004.044.003.042.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035l-.001.035-.01.034-.016.035-.025.03-.03.028-.037.024-.04.017-.043.01-.043.005-.044-.003-.042-.01-.04-.018-.036-.025-.03-.033-.026-.037-.016-.037-.009-.035-.003-.035.001-.035.01-.035.017-.034.025-.03.03-.028.037-.023.04-.018.043-.012.043-.005.044.003.043.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035l-.001.035-.01.034-.016.035-.025.03-.03.028-.037.023-.04.018-.043.012-.043.005-.044-.003-.042-.01-.04-.018-.036-.025-.03-.033-.026-.037-.016-.037-.009-.035-.003-.035.001-.035.01-.035.017-.034.025-.03.03-.028.037-.023.04-.018.043-.012.043-.005.044.003.043.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035l-.001.035-.01.034-.016.035-.025.03-.03.028-.037.023-.04.018-.043.012-.043.005-.044-.003-.042-.01-.04-.018-.036-.025-.03-.033-.026-.037-.016-.037-.009-.035-.003-.035.001-.035.01-.035.017-.034.025-.03.03-.028.037-.023.04-.018.043-.012.043-.005.044.003.043.01.04.018.036.025.03.033.026.037.016.037.009.035.003.035" />
      </svg>
    ),
    image: '/images/nike-precision-6-ad.jpg',
  },
];

export function BrandSponsor({ className = '' }) {
  const [dismissed, dismiss] = usePersistentDismissal(DISMISS_KEYS.brand);
  const [current, setCurrent] = useState(0);
  const { goHome } = useAdNavigation();

  useEffect(() => {
    const timer = setInterval(() => {
      setCurrent(prev => (prev + 1) % brandAds.length);
    }, 5000);
    return () => clearInterval(timer);
  }, []);

  if (dismissed) return null;

  const ad = brandAds[current];

  return (
    <div
      className={`brand-sponsor ${className}`}
      style={{ background: ad.gradient }}
    >
      <button className="brand-sponsor-dismiss" onClick={dismiss}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <line x1="18" y1="6" x2="6" y2="18" />
          <line x1="6" y1="6" x2="18" y2="18" />
        </svg>
      </button>

      <div className="brand-sponsor-inner">
        <div className="brand-sponsor-left">
          <span className="brand-sponsor-badge">Sponsored</span>
          <div className="brand-sponsor-logo" style={{ color: ad.accentColor }}>
            {ad.logoSvg}
          </div>
          <h3 className="brand-sponsor-name">{ad.brand}</h3>
          <p className="brand-sponsor-tagline">{ad.tagline}</p>
          <p className="brand-sponsor-offer" style={{ color: ad.accentColor }}>{ad.offer}</p>
          <button className="brand-sponsor-cta" style={{ background: ad.accentColor }} onClick={() => goHome(ad.category)}>
            Shop Now
          </button>
        </div>
        <div className="brand-sponsor-right">
          <img src={ad.image} alt={ad.brand} className="brand-sponsor-image" />
          <div className="brand-sponsor-image-glow" style={{ background: ad.accentColor }} />
        </div>
      </div>

      <div className="brand-sponsor-dots">
        {brandAds.map((_, i) => (
          <button
            key={i}
            className={`brand-sponsor-dot ${i === current ? 'active' : ''}`}
            style={i === current ? { background: ad.accentColor } : {}}
            onClick={() => setCurrent(i)}
          />
        ))}
      </div>
    </div>
  );
}
