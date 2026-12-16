import axios from 'axios';
import { startAuthentication, startRegistration } from '@simplewebauthn/browser';

export const API_BASE = import.meta.env.VITE_API_BASE || 'http://localhost:8080';

// Axios resolves paths against API_BASE itself, but anything handed to the
// browser (a tab navigation) needs a full URL: API_BASE is "/" in production,
// so naive concatenation yields "//api/...", which the browser reads as a
// protocol-relative URL with "api" as the host.
export const absoluteApiUrl = (path) =>
  new URL(
    path.replace(/^\//, ''),
    new URL(API_BASE.endsWith('/') ? API_BASE : `${API_BASE}/`, window.location.origin)
  ).href;

const api = axios.create({
  baseURL: API_BASE,
  headers: {
    'Content-Type': 'application/json',
  },
});

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  // A caller that passes its own token (fetchMe, checking a brand-new one)
  // keeps it: the stored token may belong to the session being replaced.
  if (token && !config.headers.Authorization) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

api.interceptors.response.use(
  (response) => response,
  (error) => {
    // Sign out only if the rejected token is the current one. A late 401 for
    // a token that has since been replaced (here or in another tab, which
    // every tab follows) must not end the newer session.
    const sent = error.config?.headers?.Authorization;
    const current = localStorage.getItem('token');
    if (error.response?.status === 401 && (!current || sent === `Bearer ${current}`)) {
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      window.location.href = '/login';
    }
    return Promise.reject(error);
  }
);

// Tracked jobs are paginated server-side; `q` is the free-text filter, matched
// against title, company, location, type, source and status across all pages.
export const getJobs = async ({
  status = '',
  q = '',
  page = 1,
  pageSize = 25,
  sort = '',
  order = 'asc',
} = {}) => {
  const params = { page, page_size: pageSize };
  if (status) params.status = status;
  if (q) params.q = q;
  // Sorting is server-side so it covers every page, not just the visible one.
  if (sort) {
    params.sort = sort;
    params.order = order;
  }
  const response = await api.get('/api/jobs', { params });
  const data = response.data.data || {};
  return {
    jobs: data.jobs || [],
    total: data.total || 0,
    page: data.page || page,
    pageSize: data.page_size || pageSize,
  };
};

export const getJob = async (id) => {
  const response = await api.get(`/api/jobs/${id}`);
  return response.data.data;
};

export const createJob = async (jobData) => {
  const response = await api.post('/api/jobs', jobData);
  return response.data.data;
};

export const updateJob = async (id, jobData) => {
  const response = await api.put(`/api/jobs/${id}`, jobData);
  return response.data.data;
};

export const deleteJob = async (id) => {
  await api.delete(`/api/jobs/${id}`);
};

export const updateJobStatus = async (id, status) => {
  const response = await api.patch(`/api/jobs/${id}/status`, { status });
  return response.data.data;
};

// Discovered jobs: postings surfaced by the daily scrape. Read-only apart from
// dismissing; the backend keeps a rolling 7-day window.
export const getDiscoveredJobs = async ({ includeDismissed = false } = {}) => {
  const params = includeDismissed ? { include_dismissed: 'true' } : {};
  const response = await api.get('/api/discovered-jobs', { params });
  return response.data.data || [];
};

export const dismissDiscoveredJob = async (id) => {
  const response = await api.patch(`/api/discovered-jobs/${id}/dismiss`);
  return response.data.data;
};

// Profile: per-user settings. fit_profile is the free text the daily scrape scores
// each discovered posting against.
export const getProfile = async () => {
  const response = await api.get('/api/profile');
  return response.data.data;
};

export const updateProfile = async (profile) => {
  const response = await api.put('/api/profile', profile);
  return response.data.data;
};

export const searchJobs = async (searchParams) => {
  const response = await api.post('/api/jobs/search', searchParams);
  return response.data.data;
};

export const getAttachments = async (jobId) => {
  const response = await api.get(`/api/jobs/${jobId}/attachments`);
  return response.data.data || [];
};

export const uploadAttachment = async (jobId, file, fileType) => {
  const formData = new FormData();
  formData.append('file', file);
  formData.append('file_type', fileType);
  const response = await api.post(`/api/jobs/${jobId}/attachments`, formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
  });
  return response.data.data;
};

export const downloadAttachment = async (jobId, attachmentId) => {
  try {
    const response = await api.get(`/api/jobs/${jobId}/attachments/${attachmentId}/download`, {
      responseType: 'blob',
    });

    // Create a download link
    const url = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement('a');
    link.href = url;

    // Try to get filename from content-disposition header (handles both quoted and unquoted)
    const contentDisposition = response.headers['content-disposition'];
    let fileName = 'attachment';
    if (contentDisposition) {
      // Try quoted format first: filename="name.ext"
      let fileNameMatch = contentDisposition.match(/filename="([^"]+)"/);
      if (fileNameMatch && fileNameMatch[1]) {
        fileName = fileNameMatch[1];
      } else {
        // Try unquoted format: filename=name.ext
        fileNameMatch = contentDisposition.match(/filename=([^;\s]+)/);
        if (fileNameMatch && fileNameMatch[1]) {
          fileName = fileNameMatch[1];
        }
      }
    }

    link.setAttribute('download', fileName);
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    
    // Give the browser time to initiate the download
    setTimeout(() => {
      document.body.removeChild(link);
      window.URL.revokeObjectURL(url);
    }, 100);
  } catch (err) {
    console.error('Download failed:', err);
    alert('Failed to download file. Please try again.');
  }
};

// Read an attachment in the browser instead of saving it.
//
// The tab navigates to a real URL rather than a blob: WebKit (Safari, Orion)
// downloads blob: PDFs instead of displaying them, and a blob also costs the
// browser's own viewer chrome. A tab navigation can carry no Authorization
// header, so the server hands out a short-lived token scoped to this one
// attachment and the view route authenticates from that. The page itself is
// sandboxed server-side via CSP, so an uploaded HTML page cannot reach the
// tracker's stored token.
export const openAttachment = async (jobId, attachmentId) => {
  // Opened synchronously, before any await, or the popup blocker eats it.
  const tab = window.open('', '_blank');
  if (!tab) {
    return downloadAttachment(jobId, attachmentId);
  }

  try {
    const response = await api.post(
      `/api/jobs/${jobId}/attachments/${attachmentId}/view-token`
    );
    tab.location = absoluteApiUrl(response.data.data.url);
  } catch (err) {
    console.error('Open failed:', err);
    tab.close();
    alert('Failed to open file. Please try again.');
  }
};

export const deleteAttachment = async (jobId, attachmentId) => {
  await api.delete(`/api/jobs/${jobId}/attachments/${attachmentId}`);
};

// Sign-in buttons navigate the whole page here: the browser has to actually
// leave for Google/GitHub, which an XHR can't do.
export const oauthStartUrl = (provider) => absoluteApiUrl(`/api/auth/${provider}/start`);

// Called before the token is saved, so it passes the header itself.
export const fetchMe = async (token) => {
  const res = await api.get('/api/auth/me', {
    headers: { Authorization: `Bearer ${token}` },
  });
  return res.data.data;
};

// Passkeys. Each ceremony is begin (server sends a challenge) → browser prompt
// (Touch ID, a phone, a security key) → finish (server checks the signature).
// The browser step throws a DOMException-style error, e.g. NotAllowedError when
// the user cancels; the server answers errors as { error: '<code>' }.
//
// isCurrent says whether the caller still wants this ceremony. It is checked
// once the challenge arrives, before the browser prompt opens: opening a
// prompt cancels any other, so an abandoned attempt must not open one.
const abandoned = () => new DOMException('passkey attempt superseded', 'AbortError');

export const signInWithPasskey = async ({ isCurrent = () => true } = {}) => {
  const begin = await api.post('/api/auth/passkey/login/begin');
  const { ceremony_id: ceremonyId, options } = begin.data.data;
  if (!isCurrent()) throw abandoned();
  const credential = await startAuthentication({ optionsJSON: options });
  const finish = await api.post('/api/auth/passkey/login/finish', {
    ceremony_id: ceremonyId,
    credential,
  });
  return finish.data.data;
};

export const getPasskeys = async () => {
  const response = await api.get('/api/auth/passkeys');
  return response.data.data || [];
};

export const registerPasskey = async (name, { isCurrent = () => true } = {}) => {
  const begin = await api.post('/api/auth/passkeys/register/begin');
  const { ceremony_id: ceremonyId, options } = begin.data.data;
  if (!isCurrent()) throw abandoned();
  const credential = await startRegistration({ optionsJSON: options });
  const finish = await api.post('/api/auth/passkeys/register/finish', {
    ceremony_id: ceremonyId,
    name,
    credential,
  });
  return finish.data.data;
};

export const deletePasskey = async (id) => {
  await api.delete(`/api/auth/passkeys/${id}`);
};

export default api;
