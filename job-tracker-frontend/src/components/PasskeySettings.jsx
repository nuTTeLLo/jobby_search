import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { browserSupportsWebAuthn, WebAuthnAbortService } from '@simplewebauthn/browser';
import { deletePasskey, getPasskeys, registerPasskey } from '../services/api';
import { rememberAfterLogin } from '../services/afterLogin';

// Mirrors domain.MaxPasskeyNameLength in the backend.
const MAX_NAME_LENGTH = 100;

const describeError = (error) => {
  if (error.name === 'NotAllowedError' || error.name === 'AbortError') return null;
  if (error.name === 'InvalidStateError') {
    return 'This device already has a passkey for Job Tracker.';
  }
  const code = error.response?.data?.error;
  if (code === 'reauth_required') return REAUTH_MESSAGE;
  if (code === 'expired') return 'That took too long. Please try again.';
  if (code === 'rejected') return 'The passkey could not be verified.';
  return 'Something went wrong: ' + (code || error.message);
};

// Shown when the server refuses to add a passkey to an old session.
const REAUTH_MESSAGE =
  'For security, adding a passkey needs a sign-in from the last 10 minutes. Sign in again, then add it.';

const formatDate = (value) => (value ? new Date(value).toLocaleString() : 'Never');

// Passkeys registered for signing in. Adding one happens here, while signed
// in, so only someone who already got past the Google/GitHub allow-list can.
// hasUnsavedChanges: the page has edits that leaving it (to sign in again) would lose.
export default function PasskeySettings({ hasUnsavedChanges = false }) {
  const [passkeys, setPasskeys] = useState([]);
  const [loading, setLoading] = useState(true);
  // Why the list failed to load. While set, the list is unknown, not empty.
  const [listError, setListError] = useState(null);
  // Bumped by Retry to run the load effect again.
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  // IDs whose removal is in flight, so a double click sends one DELETE.
  const [removing, setRemoving] = useState(() => new Set());
  const supported = browserSupportsWebAuthn();
  const navigate = useNavigate();
  // False once unmounted: a registration still in flight then neither opens
  // its prompt nor touches state, and an open prompt is closed.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      WebAuthnAbortService.cancelCeremony();
    };
  }, []);

  // Sign in again (any method) and come back here to add the passkey.
  const handleReauth = () => {
    if (hasUnsavedChanges && !window.confirm('You have unsaved changes to your fit profile. Leave and lose them?')) {
      return;
    }
    rememberAfterLogin('/profile');
    navigate('/login');
  };

  useEffect(() => {
    // A response for a run that has since been cleaned up (StrictMode's extra
    // run in dev, or a superseded retry) must not overwrite newer state.
    let active = true;
    getPasskeys()
      .then((list) => {
        if (!active) return;
        setPasskeys(list);
        setListError(null);
      })
      .catch((error) => {
        if (active) setListError(error.message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [loadAttempt]);

  const handleRetry = () => {
    setLoading(true);
    setLoadAttempt((n) => n + 1);
  };

  // Adding appends to the list, so it needs a complete one: not before the
  // first load settles, and not after it failed.
  const canAdd = !busy && !loading && !listError;

  const handleAdd = async () => {
    setBusy(true);
    setMessage(null);
    try {
      const added = await registerPasskey(name.trim(), { isCurrent: () => mounted.current });
      if (!mounted.current) return;
      setPasskeys((current) => [...current, added]);
      setName('');
      setMessage({ text: `Passkey "${added.name}" added`, type: 'success' });
    } catch (error) {
      const text = describeError(error);
      if (text) setMessage({ text, type: 'error' });
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (passkey) => {
    if (removing.has(passkey.id)) return;
    if (!window.confirm(`Remove the passkey "${passkey.name}"? It will no longer sign you in.`)) return;
    setMessage(null);
    setRemoving((current) => new Set(current).add(passkey.id));
    try {
      await deletePasskey(passkey.id);
      setPasskeys((current) => current.filter((p) => p.id !== passkey.id));
    } catch (error) {
      // Already gone (removed in another tab, say): that's the outcome asked for.
      if (error.response?.status === 404) {
        setPasskeys((current) => current.filter((p) => p.id !== passkey.id));
        return;
      }
      setMessage({ text: 'Failed to remove passkey: ' + error.message, type: 'error' });
    } finally {
      setRemoving((current) => {
        const next = new Set(current);
        next.delete(passkey.id);
        return next;
      });
    }
  };

  return (
    <section style={styles.section}>
      <h2 style={styles.heading}>Passkeys</h2>
      <p style={styles.subheading}>
        Sign in with Touch ID, your phone or a security key instead of Google or GitHub.
        A passkey works only on this site&apos;s address.
      </p>

      {message && (
        <div
          style={{
            ...styles.message,
            backgroundColor: message.type === 'error' ? '#f8d7da' : '#d4edda',
            color: message.type === 'error' ? '#721c24' : '#155724',
          }}
        >
          {message.text}
          {message.text === REAUTH_MESSAGE && (
            <button onClick={handleReauth} style={{ ...styles.secondaryBtn, marginLeft: '12px' }}>
              Sign in again
            </button>
          )}
        </div>
      )}

      {loading ? (
        <div style={styles.meta}>Loading...</div>
      ) : listError ? (
        <div style={styles.listError}>
          <span>Failed to load passkeys: {listError}</span>
          <button onClick={handleRetry} style={styles.secondaryBtn}>
            Retry
          </button>
        </div>
      ) : passkeys.length === 0 ? (
        <div style={styles.meta}>No passkeys yet.</div>
      ) : (
        <ul style={styles.list}>
          {passkeys.map((p) => (
            <li key={p.id} style={styles.item}>
              <div>
                <div style={styles.name}>
                  {p.name}
                  {p.synced && <span style={styles.badge}>synced</span>}
                </div>
                <div style={styles.meta}>
                  Added {formatDate(p.created_at)} · Last used {formatDate(p.last_used_at)}
                </div>
              </div>
              <button
                onClick={() => handleDelete(p)}
                disabled={removing.has(p.id)}
                style={styles.secondaryBtn}
              >
                {removing.has(p.id) ? 'Removing…' : 'Remove'}
              </button>
            </li>
          ))}
        </ul>
      )}

      {supported ? (
        <div style={styles.addRow}>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            maxLength={MAX_NAME_LENGTH}
            placeholder="Name, e.g. MacBook or iPhone"
            style={styles.input}
            disabled={!canAdd}
          />
          <button
            onClick={handleAdd}
            disabled={!canAdd}
            style={{ ...styles.primaryBtn, ...(canAdd ? {} : styles.primaryBtnDisabled) }}
          >
            {busy ? 'Waiting for passkey…' : 'Add a passkey'}
          </button>
        </div>
      ) : (
        <div style={styles.meta}>This browser does not support passkeys.</div>
      )}
    </section>
  );
}

// Matches the fit profile section above it.
const styles = {
  section: {
    marginTop: '32px',
    paddingTop: '20px',
    borderTop: '1px solid #dee2e6',
  },
  heading: {
    margin: '0 0 4px',
    fontSize: '20px',
    fontWeight: 600,
  },
  subheading: {
    margin: '0 0 16px',
    fontSize: '14px',
    color: '#6c757d',
    maxWidth: '760px',
  },
  message: {
    padding: '12px',
    borderRadius: '4px',
    marginBottom: '16px',
    fontSize: '14px',
  },
  listError: {
    display: 'flex',
    alignItems: 'center',
    gap: '12px',
    fontSize: '14px',
    color: '#721c24',
    marginBottom: '16px',
  },
  list: {
    listStyle: 'none',
    margin: '0 0 16px',
    padding: 0,
    maxWidth: '760px',
  },
  item: {
    display: 'flex',
    justifyContent: 'space-between',
    alignItems: 'center',
    gap: '12px',
    padding: '10px 12px',
    marginBottom: '8px',
    backgroundColor: 'white',
    border: '1px solid #dee2e6',
    borderRadius: '4px',
    color: '#212529',
  },
  name: {
    fontSize: '14px',
    fontWeight: 600,
  },
  badge: {
    marginLeft: '8px',
    padding: '1px 6px',
    fontSize: '11px',
    fontWeight: 500,
    borderRadius: '8px',
    backgroundColor: '#e7f1ff',
    color: '#0d6efd',
  },
  meta: {
    fontSize: '13px',
    color: '#6c757d',
  },
  addRow: {
    display: 'flex',
    gap: '8px',
    flexWrap: 'wrap',
    marginTop: '8px',
  },
  input: {
    flex: '0 1 320px',
    padding: '8px 10px',
    fontSize: '14px',
    border: '1px solid #ced4da',
    borderRadius: '4px',
    backgroundColor: 'white',
    color: '#212529',
  },
  primaryBtn: {
    padding: '8px 20px',
    backgroundColor: '#0d6efd',
    color: 'white',
    border: 'none',
    borderRadius: '4px',
    fontSize: '14px',
    cursor: 'pointer',
  },
  primaryBtnDisabled: {
    opacity: 0.5,
    cursor: 'default',
  },
  secondaryBtn: {
    padding: '6px 12px',
    fontSize: '13px',
    border: '1px solid #ced4da',
    borderRadius: '4px',
    backgroundColor: 'white',
    cursor: 'pointer',
  },
};
