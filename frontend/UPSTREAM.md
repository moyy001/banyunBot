# Frontend provenance

- Original project: https://github.com/pure-admin/pure-admin-thin
- Source commit: `f0ff132561ab684bb78379239adf29f9a38ac7f1`
- Upstream version: 6.2.0
- License: MIT (see LICENSE)

The original PureAdmin layout, sidebar, navigation tabs, theme settings, login
illustration, styling and shared components are retained. Relay-specific views
use the existing Element Plus component system. Demo API mocks are disabled.
The backend continues to authorize every request with its HttpOnly session;
the frontend's upstream UI markers do not grant access to any backend API.

Build with `pnpm install --frozen-lockfile` and `pnpm exec vite build`.
Copy `dist/` to `src/relay/static/app/` to serve it with the existing Python app.
