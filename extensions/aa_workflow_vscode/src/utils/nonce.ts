/**
 * Nonce generator for Content Security Policy
 *
 * Generates a cryptographically random nonce string for use in CSP headers
 * to allow inline scripts in webviews.
 */

import * as crypto from "node:crypto";

const NONCE_ALPHABET =
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
const NONCE_LENGTH = 32;

/**
 * Generate a cryptographically random nonce string for CSP
 * @returns A 32-character random alphanumeric string
 */
export function getNonce(): string {
  let text = "";
  for (let i = 0; i < NONCE_LENGTH; i++) {
    text += NONCE_ALPHABET.charAt(crypto.randomInt(0, NONCE_ALPHABET.length));
  }
  return text;
}
