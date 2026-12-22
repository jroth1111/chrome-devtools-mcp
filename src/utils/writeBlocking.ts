// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import {URLPattern} from '../third_party/cli.js';

const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

interface RequestInfo {
  url: string;
  method: string;
  /** Undefined if the request has no body or its body is unavailable. */
  body?: string;
}

/**
 * Whether the body only holds GraphQL queries. Anything unclear counts as a
 * write, such as a persisted query, whose text is not in the request.
 */
function isGraphqlRead(body: string): boolean {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return false;
  }
  const operations: unknown[] = Array.isArray(parsed) ? parsed : [parsed];
  return (
    operations.length > 0 &&
    operations.every(
      operation =>
        typeof operation === 'object' &&
        operation !== null &&
        'query' in operation &&
        typeof operation.query === 'string' &&
        /^\s*(?:#[^\n]*\n\s*)*(?:query\b|fragment\b|\{)/.test(operation.query) &&
        !/\b(?:mutation|subscription)\b/i.test(operation.query),
    )
  );
}

export class WriteBlocker {
  readonly #allow: URLPattern[];
  #blocked = 0;

  constructor(allow: string[] = []) {
    this.#allow = allow.map(pattern => new URLPattern(pattern));
  }

  get blocked(): number {
    return this.#blocked;
  }

  shouldBlock(request: RequestInfo): boolean {
    if (
      SAFE_METHODS.has(request.method.toUpperCase()) ||
      (request.body !== undefined && isGraphqlRead(request.body)) ||
      this.#allow.some(pattern => pattern.test(request.url))
    ) {
      return false;
    }
    this.#blocked++;
    return true;
  }
}
