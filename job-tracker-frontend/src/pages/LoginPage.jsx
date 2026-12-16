import { useEffect, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { browserSupportsWebAuthn, WebAuthnAbortService } from '@simplewebauthn/browser';
import { oauthStartUrl, signInWithPasskey } from '../services/api';
import { useAuth } from '../contexts/AuthContext';
import { takeAfterLogin } from '../services/afterLogin';

const ERROR_MESSAGES = {
  cancelled: 'Sign-in was cancelled.',
  expired: 'Sign-in took too long. Please try again.',
  state_mismatch: 'Sign-in could not be verified. Please try again.',
  not_allowed: 'That account is not allowed to use Job Tracker.',
  no_verified_email: 'Your account has no verified email address.',
  unknown_provider: 'That sign-in option is not available.',
  failed: 'Sign-in failed. Please try again.',
  passkey_rejected: 'That passkey was not accepted. It may have been removed from Job Tracker.',
  passkey_expired: 'Passkey sign-in took too long. Please try again.',
  passkey_busy: 'Too many sign-ins are in progress. Please try again in a few minutes.',
};

// Maps a failed passkey sign-in to an ERROR_MESSAGES key, or null when the
// user simply closed the browser's prompt.
const passkeyErrorCode = (error) => {
  if (error.name === 'NotAllowedError' || error.name === 'AbortError') return null;
  const code = error.response?.data?.error;
  if (code === 'not_allowed') return 'not_allowed';
  if (code === 'rejected' || code === 'expired' || code === 'busy') return `passkey_${code}`;
  return 'failed';
};

const PROVIDERS = [
  { id: 'google', label: 'Sign in with Google' },
  { id: 'github', label: 'Sign in with GitHub' },
];

export default function LoginPage() {
  const [params] = useSearchParams();
  const { login } = useAuth();
  const navigate = useNavigate();
  const [passkeyError, setPasskeyError] = useState(null);
  const [signingIn, setSigningIn] = useState(false);
  // Numbers each sign-in attempt; unmounting bumps it too. An attempt only
  // opens its prompt, and its result is only acted on, while it is still the
  // latest, so a slow one can't interrupt or replace a newer sign-in.
  const attempt = useRef(0);
  useEffect(() => () => {
    attempt.current += 1;
    // Leaving the page closes its prompt, if one is open.
    WebAuthnAbortService.cancelCeremony();
  }, []);

  const errorCode = passkeyError || params.get('error');
  const error = errorCode && (ERROR_MESSAGES[errorCode] || ERROR_MESSAGES.failed);

  const handlePasskey = async () => {
    const mine = ++attempt.current;
    setPasskeyError(null);
    setSigningIn(true);
    try {
      const { token, user } = await signInWithPasskey({ isCurrent: () => mine === attempt.current });
      if (mine !== attempt.current) return;
      login(token, user);
      navigate(takeAfterLogin(), { replace: true });
    } catch (err) {
      if (mine !== attempt.current) return;
      setPasskeyError(passkeyErrorCode(err));
      setSigningIn(false);
    }
  };

  return (
    <div style={styles.container}>
      <div style={styles.card}>
        <h2 style={styles.title}>Job Tracker</h2>
        <p style={styles.subtitle}>Sign in to your account</p>
        {error && <div style={styles.error}>{error}</div>}
        {browserSupportsWebAuthn() && (
          <>
            <button
              type="button"
              style={{ ...styles.button, ...(signingIn ? styles.buttonBusy : {}) }}
              onClick={handlePasskey}
              disabled={signingIn}
            >
              {signingIn ? 'Waiting for passkey…' : 'Sign in with a passkey'}
            </button>
            <div style={styles.divider}>or</div>
          </>
        )}
        {PROVIDERS.map(({ id, label }) => (
          <a key={id} style={styles.button} href={oauthStartUrl(id)}>
            {label}
          </a>
        ))}
      </div>
    </div>
  );
}

const styles = {
  container: {
    minHeight: '100vh',
    backgroundColor: '#f5f5f5',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
  },
  card: {
    backgroundColor: 'white',
    borderRadius: '8px',
    padding: '40px',
    boxShadow: '0 2px 8px rgba(0,0,0,0.1)',
    width: '100%',
    maxWidth: '400px',
  },
  title: {
    margin: '0 0 4px 0',
    fontSize: '24px',
    fontWeight: '600',
    color: '#0d6efd',
    textAlign: 'center',
  },
  subtitle: {
    margin: '0 0 24px 0',
    fontSize: '14px',
    color: '#6c757d',
    textAlign: 'center',
  },
  error: {
    backgroundColor: '#f8d7da',
    color: '#721c24',
    padding: '10px 12px',
    borderRadius: '4px',
    marginBottom: '16px',
    fontSize: '14px',
  },
  button: {
    display: 'block',
    width: '100%',
    padding: '10px',
    backgroundColor: '#0d6efd',
    color: 'white',
    border: 'none',
    borderRadius: '4px',
    fontSize: '14px',
    textAlign: 'center',
    textDecoration: 'none',
    boxSizing: 'border-box',
    marginTop: '12px',
    cursor: 'pointer',
  },
  buttonBusy: {
    opacity: 0.6,
    cursor: 'default',
  },
  divider: {
    margin: '16px 0 4px',
    fontSize: '13px',
    color: '#6c757d',
    textAlign: 'center',
  },
};
