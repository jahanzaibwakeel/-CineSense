import { fileURLToPath } from 'node:url';

/** @type {import('next').NextConfig} */
const apiBase = (process.env.CINESENSE_API_BASE_URL || 'http://localhost:8080').replace(/\/$/, '');

const nextConfig = {
  turbopack: { root: fileURLToPath(new URL('../../', import.meta.url)) },
  async rewrites() {
    return [
      { source: '/api/v1/discovery/:path*', destination: `${apiBase}/api/v1/discovery/:path*` },
      { source: '/api/v1/evaluation/:path*', destination: `${apiBase}/api/v1/evaluation/:path*` },
      { source: '/api/v1/catalog/:path*', destination: `${apiBase}/api/v1/catalog/:path*` },
    ];
  },
};

export default nextConfig;
