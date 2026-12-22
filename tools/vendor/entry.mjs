// Entry point for vendor/libs.js: the only third-party code the viewer loads.
export { scryptAsync } from '@noble/hashes/scrypt.js';
export { poly1305 } from '@noble/ciphers/_poly1305.js';
export { decompress as zstdDecompress } from 'fzstd';
