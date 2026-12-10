import { createContext, useContext, useState, useCallback, useEffect } from 'react';
import { api } from '../services/client';

const AdminContext = createContext();

const ADMIN_STORAGE_KEY = 'tradehub_admin_auth';

export const useAdmin = () => {
  const context = useContext(AdminContext);
  if (!context) {
    throw new Error('useAdmin must be used within AdminProvider');
  }
  return context;
};

export const AdminProvider = ({ children }) => {
  const [isAdminAuth, setIsAdminAuth] = useState(() => {
    return !!localStorage.getItem('tradehub_admin_token');
  });
  const [adminToken, setAdminToken] = useState(() => localStorage.getItem('tradehub_admin_token') || '');
  const [adminLoginError, setAdminLoginError] = useState('');

  useEffect(() => {
    if (isAdminAuth && adminToken) {
      localStorage.setItem('tradehub_admin_token', adminToken);
    } else {
      localStorage.removeItem('tradehub_admin_token');
    }
  }, [isAdminAuth, adminToken]);

  const applySession = useCallback((token) => {
    localStorage.setItem('tradehub_admin_token', token);
    setAdminToken(token);
    setIsAdminAuth(true);
    setAdminLoginError('');
  }, []);

  const adminLogin = useCallback(async (password) => {
    try {
      const result = await api.admin.login({ email: 'admin@tradehub.com', password });
      if (result?.token) {
        applySession(result.token);
        return { success: true };
      }
      if (result?.twoFactorRequired && result?.challengeToken) {
        setAdminLoginError('');
        return {
          success: false,
          twoFactorRequired: true,
          challengeToken: result.challengeToken,
          methods: result.methods || ['totp', 'backup'],
        };
      }
      if (result?.adminSetupRequired && result?.setupToken) {
        setAdminLoginError('');
        return { success: false, setupRequired: true, setupToken: result.setupToken };
      }
      throw new Error('No token returned');
    } catch (err) {
      const message = err?.message || '';
      const lower = message.toLowerCase();
      const isNetworkError = err instanceof TypeError || lower.includes('fetch') || lower.includes('failed to fetch');
      // The login route is rate limited (15 attempts / 15 min). Reporting that
      // as "Invalid admin credentials" makes a locked-out admin keep retyping
      // a password that was correct all along.
      const isRateLimited = /too many|try again|rate limit|429/.test(lower);
      const friendly = isNetworkError
        ? 'Cannot reach the server. Make sure the backend is running.'
        : isRateLimited
          ? message
          : message && !/invalid admin credentials/i.test(message)
            ? `Admin login failed: ${message}`
            : 'Invalid admin credentials';
      setAdminLoginError(friendly);
      return { success: false, error: friendly };
    }
  }, [applySession]);

  const verifyAdminTwoFactor = useCallback(async (challengeToken, code) => {
    try {
      const result = await api.admin.verifyTwoFactor({ challengeToken, code });
      if (!result?.token) throw new Error('No token returned');
      applySession(result.token);
      return { success: true };
    } catch (err) {
      const message = err?.message || 'Invalid authentication code';
      setAdminLoginError(message);
      return { success: false, error: message };
    }
  }, [applySession]);

  const requestAdminEmail = useCallback(async (challengeToken) => {
    try {
      const result = await api.admin.requestTwoFactorEmail({ challengeToken });
      return { success: true, message: result.message, devCode: result.devCode };
    } catch (err) {
      return { success: false, error: err?.message || 'Could not send the email' };
    }
  }, []);

  const startAdminEnrollment = useCallback(async (setupToken) => {
    try {
      const result = await api.admin.twoFactorSetup({ setupToken });
      return { success: true, setup: result };
    } catch (err) {
      return { success: false, error: err?.message || 'Could not start setup' };
    }
  }, []);

  const confirmAdminEnrollment = useCallback(async (setupToken, code) => {
    try {
      const result = await api.admin.twoFactorEnable({ setupToken, code });
      if (!result?.token) throw new Error('No token returned');
      applySession(result.token);
      return { success: true, backupCodes: result.backupCodes || [] };
    } catch (err) {
      const message = err?.message || 'Could not enable two-factor authentication';
      setAdminLoginError(message);
      return { success: false, error: message };
    }
  }, [applySession]);

  const adminLogout = useCallback(() => {
    setIsAdminAuth(false);
    setAdminToken('');
    setAdminLoginError('');
    localStorage.removeItem('tradehub_admin_token');
  }, []);

  useEffect(() => {
    const onExpired = () => {
      setIsAdminAuth(false);
      setAdminToken('');
      localStorage.removeItem('tradehub_admin_token');
    };
    window.addEventListener('adminSessionExpired', onExpired);
    return () => window.removeEventListener('adminSessionExpired', onExpired);
  }, []);

  const value = {
    isAdminAuth,
    adminToken,
    adminLogin,
    verifyAdminTwoFactor,
    requestAdminEmail,
    startAdminEnrollment,
    confirmAdminEnrollment,
    adminLogout,
    adminLoginError,
  };

  return (
    <AdminContext.Provider value={value}>
      {children}
    </AdminContext.Provider>
  );
};

export default AdminContext;
