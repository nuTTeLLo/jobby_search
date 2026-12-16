import { Fragment } from 'react';
import { Navigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';

export default function ProtectedRoute({ children }) {
  const { isAuthenticated, user } = useAuth();
  if (!isAuthenticated) return <Navigate to="/login" replace />;
  // Keyed by account: if another tab switches this browser to a different
  // account, the page remounts and loads that account's data, rather than
  // keeping the old account's (and saving its unsaved edits under the new one).
  return <Fragment key={user?.id}>{children}</Fragment>;
}
