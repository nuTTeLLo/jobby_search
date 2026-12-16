// Where to go once the next sign-in completes. Kept in sessionStorage (this
// tab only) because a Google/GitHub sign-in leaves the app and comes back
// through /auth/callback, losing any in-memory state.
const KEY = 'afterLogin';

export const rememberAfterLogin = (path) => sessionStorage.setItem(KEY, path);

// Returns the remembered path once, or '/' if there is none. Only same-app
// paths are honoured ("/x", not "//host" or a full URL).
export const takeAfterLogin = () => {
  const path = sessionStorage.getItem(KEY);
  sessionStorage.removeItem(KEY);
  return path && path.startsWith('/') && !path.startsWith('//') ? path : '/';
};
