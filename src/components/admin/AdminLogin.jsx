import { useState } from 'react';
import { useAdmin } from '../../context/AdminContext';
import { ShieldIcon, XIcon } from '../../pages/admin/Icons';
import './AdminLogin.css';

export default function AdminLogin({ onClose, onSuccess }) {
  const {
    adminLogin,
    verifyAdminTwoFactor,
    requestAdminEmail,
    startAdminEnrollment,
    confirmAdminEnrollment,
    adminLoginError,
  } = useAdmin();
  const [step, setStep] = useState('password');
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');
  const [challengeToken, setChallengeToken] = useState('');
  const [setupToken, setSetupToken] = useState('');
  const [setup, setSetup] = useState(null);
  const [methods, setMethods] = useState(['totp', 'backup']);
  const [emailMessage, setEmailMessage] = useState('');
  const [emailBusy, setEmailBusy] = useState(false);
  const [backupCodes, setBackupCodes] = useState([]);
  const [loading, setLoading] = useState(false);
  const [localError, setLocalError] = useState('');

  const finish = () => {
    if (onSuccess) onSuccess();
    else if (onClose) onClose();
  };

  const beginSetup = async (token) => {
    setSetupToken(token);
    setStep('setup');
    setSetup(null);
    setCode('');
    setLocalError('');
    const result = await startAdminEnrollment(token);
    if (result.success) setSetup(result.setup);
    else setLocalError(result.error || 'Could not start two-factor setup');
  };

  const handlePassword = async (e) => {
    e.preventDefault();
    setLoading(true);
    setLocalError('');
    await new Promise((r) => setTimeout(r, 300));
    const result = await adminLogin(password);
    setLoading(false);
    if (result.success) {
      finish();
    } else if (result.twoFactorRequired) {
      setChallengeToken(result.challengeToken);
      setMethods(result.methods || ['totp', 'backup']);
      setCode('');
      setEmailMessage('');
      setStep('verify');
    } else if (result.setupRequired) {
      await beginSetup(result.setupToken);
    }
  };

  const handleVerify = async (e) => {
    e.preventDefault();
    if (!code.trim()) {
      setLocalError('Enter your authentication code');
      return;
    }
    setLoading(true);
    setLocalError('');
    const result = await verifyAdminTwoFactor(challengeToken, code.trim());
    setLoading(false);
    if (result.success) finish();
    else setLocalError(result.error || 'Invalid authentication code');
  };

  const handleEmail = async () => {
    setEmailBusy(true);
    setLocalError('');
    setEmailMessage('');
    const result = await requestAdminEmail(challengeToken);
    setEmailBusy(false);
    if (result.success) {
      setEmailMessage(result.message || 'Check your email for the code');
      if (result.devCode) setCode(result.devCode);
    } else {
      setLocalError(result.error || 'Could not send the email');
    }
  };

  const handleEnroll = async (e) => {
    e.preventDefault();
    if (!code.trim()) {
      setLocalError('Enter the 6-digit code from your app');
      return;
    }
    setLoading(true);
    setLocalError('');
    const result = await confirmAdminEnrollment(setupToken, code.trim());
    setLoading(false);
    if (result.success) {
      setBackupCodes(result.backupCodes || []);
      setStep('codes');
    } else {
      setLocalError(result.error || 'Could not enable two-factor authentication');
    }
  };

  const errorText = localError || adminLoginError;

  const titles = {
    password: ['Admin Login', 'Enter the admin password to access the panel.'],
    verify: ['Two-Step Verification', 'Enter the code from your authenticator app, a backup code, or request an email code.'],
    setup: ['Protect the Admin Panel', 'Scan the QR code with an authenticator app, then enter the 6-digit code to finish setting up two-factor authentication.'],
    codes: ['Save your backup codes', 'Each backup code can sign you in once if you lose your authenticator. Store them somewhere safe.'],
  };
  const [title, subtitle] = titles[step];

  return (
    <div className="admin-login-overlay" onClick={onClose}>
      <div className="admin-login-card" onClick={(e) => e.stopPropagation()}>
        <button type="button" className="admin-login-close" onClick={onClose}>
          <XIcon size={20} />
        </button>
        <div className="admin-login-icon">
          <ShieldIcon size={40} />
        </div>
        <h2>{title}</h2>
        <p>{subtitle}</p>

        {step === 'password' && (
          <form onSubmit={handlePassword}>
            <input
              type="password"
              placeholder="Admin password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoFocus
            />
            {errorText && <p className="admin-login-error">{errorText}</p>}
            <button type="submit" disabled={!password || loading}>
              {loading ? 'Verifying...' : 'Enter Admin Panel'}
            </button>
          </form>
        )}

        {step === 'verify' && (
          <form onSubmit={handleVerify}>
            <input
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              placeholder="123456 or backup code"
              value={code}
              onChange={(e) => {
                setCode(e.target.value);
                if (localError) setLocalError('');
              }}
              autoFocus
            />
            {errorText && <p className="admin-login-error">{errorText}</p>}
            {emailMessage && <p className="admin-login-note">{emailMessage}</p>}
            <button type="submit" disabled={loading}>
              {loading ? 'Verifying...' : 'Verify & Enter'}
            </button>
            {methods.includes('email') && (
              <button type="button" className="admin-login-link" onClick={handleEmail} disabled={emailBusy}>
                {emailBusy ? 'Sending...' : 'Email me a code instead'}
              </button>
            )}
          </form>
        )}

        {step === 'setup' && (
          <form onSubmit={handleEnroll}>
            {setup?.qrDataUrl && (
              <img className="admin-login-qr" src={setup.qrDataUrl} alt="Authenticator QR code" width={180} height={180} />
            )}
            {setup?.secret && (
              <p className="admin-login-note">
                Can't scan? Enter this key:
                <br />
                <code>{setup.secret}</code>
              </p>
            )}
            <input
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={6}
              placeholder="123456"
              value={code}
              onChange={(e) => {
                setCode(e.target.value);
                if (localError) setLocalError('');
              }}
              autoFocus
            />
            {errorText && <p className="admin-login-error">{errorText}</p>}
            <button type="submit" disabled={loading || !setup}>
              {loading ? 'Enabling...' : 'Enable & Enter'}
            </button>
          </form>
        )}

        {step === 'codes' && (
          <div className="admin-login-codes">
            <div className="admin-login-code-grid">
              {backupCodes.map((item) => (
                <code key={item}>{item}</code>
              ))}
            </div>
            <button type="button" onClick={finish}>
              I've saved my codes
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
