import { useEffect, useRef, useState } from 'react';
import { useAuth } from '../context/AuthContext';
import { isPasskeySupported, passkeySupport } from '../services/webauthn';
import { useToast } from '../components/ui/Toast';
import { TradeHubLogo } from '../components/ui';
import { SocialAuthButtons } from '../components/features';
import './Auth.css';

export default function Login({ onSwitchToSignup, onForgotPassword, onClose }) {
  const {
    login,
    verifyTwoFactorLogin,
    requestTwoFactorEmail,
    startTwoFactorEnrollment,
    confirmTwoFactorEnrollment,
    isLoading,
    error,
    clearError,
    requestPhoneCode,
    loginWithPhone,
    signInWithPasskey,
  } = useAuth();
  const { addToast } = useToast();

  const [method, setMethod] = useState('email');
  const [formData, setFormData] = useState({
    email: '',
    password: '',
    phone: '',
    code: '',
    rememberMe: false,
  });
  const [showPassword, setShowPassword] = useState(false);
  const [validationErrors, setValidationErrors] = useState({});
  const [codeSent, setCodeSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [passkeyBusy, setPasskeyBusy] = useState(false);
  const [passkeyInfo, setPasskeyInfo] = useState({ supported: false, platform: false, conditional: false });
  const [challengeToken, setChallengeToken] = useState('');
  const [twoFactorCode, setTwoFactorCode] = useState('');
  const [twoFactorBusy, setTwoFactorBusy] = useState(false);
  const [twoFactorError, setTwoFactorError] = useState('');
  const [emailCodeBusy, setEmailCodeBusy] = useState(false);
  const [emailCodeMessage, setEmailCodeMessage] = useState('');
  const [enrollToken, setEnrollToken] = useState('');
  const [enrollSetup, setEnrollSetup] = useState(null);
  const [enrollCode, setEnrollCode] = useState('');
  const [enrollBusy, setEnrollBusy] = useState(false);
  const [enrollError, setEnrollError] = useState('');
  const [backupCodes, setBackupCodes] = useState([]);

  const passkeySupported = isPasskeySupported();
  const activeBusy = busy || isLoading;
  // A fingerprint/face sensor is present, so we can honestly call this
  // "fingerprint sign-in" rather than the vaguer "passkey".
  const fingerprint = passkeyInfo.platform;
  const conditionalStarted = useRef(false);

  useEffect(() => {
    let active = true;
    passkeySupport().then((support) => {
      if (active) setPasskeyInfo(support);
    });
    return () => { active = false; };
  }, []);

  // WebAuthn autofill: when the browser supports conditional mediation, start
  // a background ceremony so the saved passkey (fingerprint) shows up inline in
  // the email field without any modal until the user picks it.
  useEffect(() => {
    if (!passkeySupported || !passkeyInfo.conditional || method !== 'email') return undefined;
    if (conditionalStarted.current) return undefined;
    conditionalStarted.current = true;

    let cancelled = false;
    (async () => {
      const result = await signInWithPasskey(undefined, { mediation: 'conditional' });
      if (!cancelled && result?.success) {
        addToast('Signed in with your fingerprint', 'success');
        if (onClose) onClose();
      }
    })();

    return () => { cancelled = true; };
  }, [passkeySupported, passkeyInfo.conditional, method, signInWithPasskey, addToast, onClose]);

  const validateEmailForm = () => {
    const errors = {};

    if (!formData.email) {
      errors.email = 'Email is required';
    } else if (!/\S+@\S+\.\S+/.test(formData.email)) {
      errors.email = 'Please enter a valid email';
    }

    if (!formData.password) {
      errors.password = 'Password is required';
    } else if (formData.password.length < 6) {
      errors.password = 'Password must be at least 6 characters';
    }

    setValidationErrors(errors);
    return Object.keys(errors).length === 0;
  };

  const validatePhoneForm = (requireCode) => {
    const errors = {};

    if (!formData.phone) {
      errors.phone = 'Phone number is required';
    } else if (formData.phone.replace(/\D/g, '').length < 7) {
      errors.phone = 'Please enter a valid phone number';
    }

    if (requireCode) {
      if (!formData.code) {
        errors.code = 'Enter the code we sent you';
      } else if (!/^\d{6}$/.test(formData.code)) {
        errors.code = 'The code is 6 digits';
      }
    }

    setValidationErrors(errors);
    return Object.keys(errors).length === 0;
  };

  const beginEnrollment = async (token) => {
    setEnrollToken(token);
    setEnrollSetup(null);
    setEnrollCode('');
    setEnrollError('');
    const result = await startTwoFactorEnrollment(token);
    if (result.success) setEnrollSetup(result.setup);
    else setEnrollError(result.error || 'Could not start two-factor setup');
  };

  const handleResumeTwoFactor = (result) => {
    if (result.twoFactorRequired) {
      setChallengeToken(result.challengeToken);
      setTwoFactorCode('');
      setTwoFactorError('');
      setEmailCodeMessage('');
      return;
    }
    if (result.enrollRequired) {
      beginEnrollment(result.enrollToken);
      return;
    }
    addToast(result.error || 'Sign-in failed', 'error');
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    clearError();

    if (method === 'phone') {
      if (!validatePhoneForm(codeSent)) return;

      if (!codeSent) {
        setBusy(true);
        try {
          const result = await requestPhoneCode(formData.phone);
          setCodeSent(true);
          // The server echoes the code in development so the flow can be
          // tried without an SMS gateway.
          if (result.devCode) {
            setFormData((prev) => ({ ...prev, code: result.devCode }));
            addToast(`Dev mode: your code is ${result.devCode}`, 'info');
          } else {
            addToast(result.message || 'Code sent', 'success');
          }
        } catch (err) {
          addToast(err.message || 'Could not send the code', 'error');
        } finally {
          setBusy(false);
        }
        return;
      }

      const result = await loginWithPhone(formData.phone, formData.code);
      if (result.success) {
        addToast('Welcome back!', 'success');
        if (onClose) onClose();
      } else {
        handleResumeTwoFactor(result);
      }
      return;
    }

    if (!validateEmailForm()) return;

    const result = await login(formData.email, formData.password);

    if (result.success) {
      addToast('Welcome back!', 'success');
      if (onClose) onClose();
    } else {
      handleResumeTwoFactor(result);
    }
  };

  const handleTwoFactorSubmit = async (e) => {
    e.preventDefault();
    if (!twoFactorCode.trim()) {
      setTwoFactorError('Enter your authentication code');
      return;
    }
    setTwoFactorBusy(true);
    setTwoFactorError('');
    const result = await verifyTwoFactorLogin(challengeToken, twoFactorCode.trim());
    setTwoFactorBusy(false);
    if (result.success) {
      addToast('Welcome back!', 'success');
      if (onClose) onClose();
    } else {
      setTwoFactorError(result.error || 'Invalid authentication code');
    }
  };

  const handleEmailCode = async () => {
    setEmailCodeBusy(true);
    setTwoFactorError('');
    setEmailCodeMessage('');
    const result = await requestTwoFactorEmail(challengeToken);
    setEmailCodeBusy(false);
    if (result.success) {
      setEmailCodeMessage(result.message || 'Check your email for the code');
      if (result.devCode) {
        setTwoFactorCode(result.devCode);
        addToast(`Dev mode: your code is ${result.devCode}`, 'info');
      }
    } else {
      setTwoFactorError(result.error || 'Could not send the email');
    }
  };

  const handleEnrollSubmit = async (e) => {
    e.preventDefault();
    if (!enrollCode.trim()) {
      setEnrollError('Enter the 6-digit code from your app');
      return;
    }
    setEnrollBusy(true);
    setEnrollError('');
    const result = await confirmTwoFactorEnrollment(enrollToken, enrollCode.trim());
    setEnrollBusy(false);
    if (result.success) {
      setBackupCodes(result.backupCodes || []);
      addToast('Two-factor authentication enabled', 'success');
    } else {
      setEnrollError(result.error || 'Could not enable two-factor authentication');
    }
  };

  const handlePasskey = async () => {
    clearError();
    setPasskeyBusy(true);
    try {
      // Passing the email scopes the fingerprint prompt to this account when
      // the user is on the email tab.
      const email = method === 'email' && /\S+@\S+\.\S+/.test(formData.email)
        ? formData.email.trim()
        : undefined;
      const result = await signInWithPasskey(email);
      if (result.success) {
        addToast('Signed in with your fingerprint', 'success');
        if (onClose) onClose();
      } else {
        handleResumeTwoFactor(result);
      }
    } finally {
      setPasskeyBusy(false);
    }
  };

  const handleChange = (e) => {
    const { name, value, type, checked } = e.target;
    setFormData(prev => ({
      ...prev,
      [name]: type === 'checkbox' ? checked : value,
    }));

    if (validationErrors[name]) {
      setValidationErrors(prev => ({ ...prev, [name]: '' }));
    }
    if (error) clearError();
  };

  const switchMethod = (next) => {
    if (next === method) return;
    setMethod(next);
    setValidationErrors({});
    setCodeSent(false);
    if (error) clearError();
  };

  if (backupCodes.length) {
    return (
      <div className="auth-page">
        <div className="auth-container">
          <div className="auth-header">
            <div className="auth-logo">
              <TradeHubLogo size={48} />
            </div>
            <h1>Save your backup codes</h1>
            <p>Each code can sign you in once if you lose access to your authenticator app. Store them somewhere safe.</p>
          </div>
          <div className="auth-form">
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8, fontFamily: 'monospace', textAlign: 'center' }}>
              {backupCodes.map((code) => (
                <code key={code} style={{ padding: '8px 10px', background: 'var(--bg-secondary)', borderRadius: 8 }}>{code}</code>
              ))}
            </div>
            <button
              type="button"
              className="auth-submit-btn"
              onClick={() => { if (onClose) onClose(); }}
            >
              I've saved my codes
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (enrollToken) {
    return (
      <div className="auth-page">
        <div className="auth-container">
          <div className="auth-header">
            <div className="auth-logo">
              <TradeHubLogo size={48} />
            </div>
            <h1>Secure your account</h1>
            <p>Add an authenticator app to protect your account, then enter the 6-digit code it shows.</p>
          </div>
          <div className="auth-form">
            {enrollError && (
              <div className="auth-error">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="10" />
                  <line x1="12" y1="8" x2="12" y2="12" />
                  <line x1="12" y1="16" x2="12.01" y2="16" />
                </svg>
                {enrollError}
              </div>
            )}
            {enrollSetup?.qrDataUrl && (
              <div style={{ textAlign: 'center' }}>
                <img src={enrollSetup.qrDataUrl} alt="Authenticator QR code" width={180} height={180} />
              </div>
            )}
            {enrollSetup?.secret && (
              <div style={{ textAlign: 'center', fontSize: 13, color: 'var(--text-secondary)' }}>
                Can't scan? Enter this key manually:
                <div style={{ fontFamily: 'monospace', fontSize: 14, color: 'var(--text-primary)', marginTop: 4, wordBreak: 'break-all' }}>
                  {enrollSetup.secret}
                </div>
              </div>
            )}
            <form onSubmit={handleEnrollSubmit} style={{ display: 'contents' }}>
              <div className="form-group">
                <label htmlFor="enrollCode">Authentication code</label>
                <div className="input-wrapper">
                  <input
                    type="text"
                    id="enrollCode"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={6}
                    placeholder="123456"
                    value={enrollCode}
                    onChange={(e) => {
                      setEnrollCode(e.target.value);
                      if (enrollError) setEnrollError('');
                    }}
                  />
                </div>
              </div>
              <button type="submit" className="auth-submit-btn" disabled={enrollBusy || isLoading}>
                {enrollBusy || isLoading ? <span className="loading-spinner"></span> : 'Enable & Continue'}
              </button>
            </form>
          </div>
        </div>
      </div>
    );
  }

  if (challengeToken) {
    return (
      <div className="auth-page">
        <div className="auth-container">
          <div className="auth-header">
            <div className="auth-logo">
              <TradeHubLogo size={48} />
            </div>
            <h1>Two-Step Verification</h1>
            <p>Enter the 6-digit code from your authenticator app, or one of your backup codes.</p>
          </div>

          <form className="auth-form" onSubmit={handleTwoFactorSubmit}>
            {twoFactorError && (
              <div className="auth-error">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="10" />
                  <line x1="12" y1="8" x2="12" y2="12" />
                  <line x1="12" y1="16" x2="12.01" y2="16" />
                </svg>
                {twoFactorError}
              </div>
            )}

            <div className="form-group">
              <label htmlFor="twoFactorCode">Authentication code</label>
              <div className="input-wrapper">
                <svg className="input-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                  <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                </svg>
                <input
                  type="text"
                  id="twoFactorCode"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  autoFocus
                  maxLength={20}
                  placeholder="123456 or backup code"
                  value={twoFactorCode}
                  onChange={(e) => {
                    setTwoFactorCode(e.target.value);
                    if (twoFactorError) setTwoFactorError('');
                  }}
                />
              </div>
            </div>

            <button type="submit" className="auth-submit-btn" disabled={twoFactorBusy || isLoading}>
              {twoFactorBusy || isLoading ? <span className="loading-spinner"></span> : 'Verify & Sign In'}
            </button>

            {emailCodeMessage && (
              <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>{emailCodeMessage}</p>
            )}

            <button
              type="button"
              className="auth-link-btn"
              onClick={handleEmailCode}
              disabled={emailCodeBusy}
            >
              {emailCodeBusy ? 'Sending...' : 'Email me a code instead'}
            </button>

            <button
              type="button"
              className="auth-link-btn"
              onClick={() => {
                setChallengeToken('');
                setTwoFactorCode('');
                setTwoFactorError('');
                setEmailCodeMessage('');
              }}
            >
              Back to sign in
            </button>
          </form>
        </div>
      </div>
    );
  }

  return (
    <div className="auth-page">
      <div className="auth-container">
        <div className="auth-header">
          <div className="auth-logo">
            <TradeHubLogo size={48} />
          </div>
          <h1>Welcome Back</h1>
          <p>Sign in to continue trading</p>
        </div>

        <div className="auth-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={method === 'email'}
            className={`auth-tab ${method === 'email' ? 'active' : ''}`}
            onClick={() => switchMethod('email')}
          >
            Email
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={method === 'phone'}
            className={`auth-tab ${method === 'phone' ? 'active' : ''}`}
            onClick={() => switchMethod('phone')}
          >
            Phone
          </button>
        </div>

        <form className="auth-form" onSubmit={handleSubmit}>
          {error && (
            <div className="auth-error">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <circle cx="12" cy="12" r="10" />
                <line x1="12" y1="8" x2="12" y2="12" />
                <line x1="12" y1="16" x2="12.01" y2="16" />
              </svg>
              {error}
            </div>
          )}

          {method === 'phone' ? (
            <>
              <div className="form-group">
                <label htmlFor="phone">Phone number</label>
                <div className="input-wrapper">
                  <svg className="input-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.9.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92z" />
                  </svg>
                  <input
                    type="tel"
                    id="phone"
                    name="phone"
                    autoComplete="tel"
                    placeholder="0803 123 4567"
                    value={formData.phone}
                    onChange={handleChange}
                    className={validationErrors.phone ? 'error' : ''}
                  />
                </div>
                {validationErrors.phone && (
                  <span className="field-error">{validationErrors.phone}</span>
                )}
              </div>

              {codeSent && (
                <div className="form-group">
                  <label htmlFor="code">Verification code</label>
                  <div className="input-wrapper">
                    <svg className="input-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                      <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                    </svg>
                    <input
                      type="text"
                      id="code"
                      name="code"
                      inputMode="numeric"
                      autoComplete="one-time-code"
                      maxLength={6}
                      placeholder="6-digit code"
                      value={formData.code}
                      onChange={handleChange}
                      className={validationErrors.code ? 'error' : ''}
                    />
                  </div>
                  {validationErrors.code && (
                    <span className="field-error">{validationErrors.code}</span>
                  )}
                  <button
                    type="button"
                    className="auth-link-btn"
                    onClick={() => {
                      setFormData(prev => ({ ...prev, code: '' }));
                      setCodeSent(false);
                    }}
                  >
                    Use a different number
                  </button>
                </div>
              )}

              <button
                type="submit"
                className="auth-submit-btn"
                disabled={activeBusy}
              >
                {activeBusy ? (
                  <span className="loading-spinner"></span>
                ) : (
                  codeSent ? 'Sign In' : 'Send code'
                )}
              </button>
            </>
          ) : (
            <>
              <div className="form-group">
                <label htmlFor="email">Email</label>
                <div className="input-wrapper">
                  <svg className="input-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z" />
                    <polyline points="22,6 12,13 2,6" />
                  </svg>
                  <input
                    type="email"
                    id="email"
                    name="email"
                    autoComplete={passkeyInfo.conditional ? 'username webauthn' : 'email'}
                    placeholder="Enter your email"
                    value={formData.email}
                    onChange={handleChange}
                    className={validationErrors.email ? 'error' : ''}
                  />
                </div>
                {validationErrors.email && (
                  <span className="field-error">{validationErrors.email}</span>
                )}
              </div>

              <div className="form-group">
                <label htmlFor="password">Password</label>
                <div className="input-wrapper">
                  <svg className="input-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                    <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                  </svg>
                  <input
                    type={showPassword ? 'text' : 'password'}
                    id="password"
                    name="password"
                    autoComplete="current-password"
                    placeholder="Enter your password"
                    value={formData.password}
                    onChange={handleChange}
                    className={validationErrors.password ? 'error' : ''}
                  />
                  <button
                    type="button"
                    className="password-toggle"
                    onClick={() => setShowPassword(!showPassword)}
                    aria-label={showPassword ? 'Hide password' : 'Show password'}
                  >
                    {showPassword ? (
                      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" />
                        <line x1="1" y1="1" x2="23" y2="23" />
                      </svg>
                    ) : (
                      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                        <circle cx="12" cy="12" r="3" />
                      </svg>
                    )}
                  </button>
                </div>
                {validationErrors.password && (
                  <span className="field-error">{validationErrors.password}</span>
                )}
              </div>

              <div className="form-options">
                <label className="checkbox-label">
                  <input
                    type="checkbox"
                    name="rememberMe"
                    checked={formData.rememberMe}
                    onChange={handleChange}
                  />
                  <span className="checkbox-custom"></span>
                  Remember me
                </label>
                <button
                  type="button"
                  className="forgot-password-btn"
                  onClick={onForgotPassword}
                >
                  Forgot password?
                </button>
              </div>

              <button
                type="submit"
                className="auth-submit-btn"
                disabled={isLoading}
              >
                {isLoading ? (
                  <span className="loading-spinner"></span>
                ) : (
                  'Sign In'
                )}
              </button>
            </>
          )}
        </form>

        {passkeySupported && (
          <div className="auth-passkey">
            <div className="auth-divider">
              <span>or</span>
            </div>
            <button
              type="button"
              className="auth-passkey-img-btn"
              onClick={handlePasskey}
              disabled={passkeyBusy}
              aria-label={fingerprint ? 'Sign in with your fingerprint' : 'Sign in with a passkey'}
              title={fingerprint ? 'Sign in with your fingerprint' : 'Sign in with a passkey'}
            >
              {passkeyBusy ? (
                <span className="loading-spinner"></span>
              ) : (
                <img
                  src="/images/fingerprint.svg"
                  alt=""
                  className="auth-passkey-img"
                  width="84"
                  height="84"
                  draggable={false}
                />
              )}
            </button>
            <p className="auth-passkey-caption">
              {fingerprint ? 'Sign in with your fingerprint' : 'Sign in with a passkey'}
              <span>
                {fingerprint
                  ? 'Tap the thumbprint to use your phone or device unlock'
                  : passkeyInfo.conditional
                    ? 'Look for your passkey in the email field, or tap to choose one'
                    : 'Tap to use your phone or device unlock'}
              </span>
            </p>
          </div>
        )}

        <SocialAuthButtons
          onClose={onClose}
          onTwoFactorRequired={(token) => {
            setChallengeToken(token);
            setTwoFactorCode('');
            setTwoFactorError('');
            setEmailCodeMessage('');
          }}
          onEnrollRequired={beginEnrollment}
        />

        <div className="auth-footer">
          <p>
            Don't have an account?{' '}
            <button type="button" onClick={onSwitchToSignup}>
              Sign Up
            </button>
          </p>
        </div>
      </div>
    </div>
  );
}