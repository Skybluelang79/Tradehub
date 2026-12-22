import { describe, it, expect, jest, afterEach } from '@jest/globals';
import crypto from 'crypto';
import jwt from 'jsonwebtoken';
import { verifyFirebaseIdToken } from '../src/firebase.js';

const { publicKey, privateKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
const jwk = { ...publicKey.export({ format: 'jwk' }), kid: 'test-kid', alg: 'RS256', use: 'sig' };
const PROJECT_ID = 'tradehub-test';

function signToken(claims, header = {}) {
  return jwt.sign(claims, privateKey, {
    algorithm: 'RS256',
    keyid: 'test-kid',
    issuer: `https://securetoken.google.com/${PROJECT_ID}`,
    audience: PROJECT_ID,
    ...header,
  });
}

const originalFetch = global.fetch;

function mockJwks() {
  global.fetch = jest.fn(async () => ({
    ok: true,
    headers: { get: () => 'public, max-age=3600' },
    json: async () => ({ keys: [jwk] }),
  }));
}

afterEach(() => {
  global.fetch = originalFetch;
});

describe('verifyFirebaseIdToken', () => {
  it('accepts a valid Firebase ID token', async () => {
    mockJwks();
    const token = signToken({ sub: 'uid-1', email: 'user@example.com', email_verified: true });
    const decoded = await verifyFirebaseIdToken(token, PROJECT_ID);
    expect(decoded.sub).toBe('uid-1');
    expect(decoded.email).toBe('user@example.com');
  });

  it('rejects a token for another project', async () => {
    mockJwks();
    const token = signToken({ sub: 'uid-1' }, { audience: 'other-project' });
    expect(await verifyFirebaseIdToken(token, PROJECT_ID)).toBeNull();
  });

  it('rejects a token from another issuer', async () => {
    mockJwks();
    const token = signToken({ sub: 'uid-1' }, { issuer: 'https://securetoken.google.com/other-project' });
    expect(await verifyFirebaseIdToken(token, PROJECT_ID)).toBeNull();
  });

  it('rejects a token with an unknown key id', async () => {
    mockJwks();
    const token = jwt.sign(
      { sub: 'uid-1' },
      privateKey,
      {
        algorithm: 'RS256',
        keyid: 'unknown-kid',
        issuer: `https://securetoken.google.com/${PROJECT_ID}`,
        audience: PROJECT_ID,
      }
    );
    expect(await verifyFirebaseIdToken(token, PROJECT_ID)).toBeNull();
  });
});
