// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import {execFile} from 'node:child_process';
import path from 'node:path';

import type {Browser} from '../third_party/browser.js';
import {zod} from '../third_party/index.js';

// The user may have to approve the request in the 1Password app first.
const OP_TIMEOUT_MS = 120_000;

const urlsSchema = zod.array(zod.object({href: zod.string()})).default([]);

const itemSummarySchema = zod.object({
  id: zod.string(),
  title: zod.string(),
  additional_information: zod.string().optional(),
  vault: zod.object({name: zod.string().default('')}),
  urls: urlsSchema,
});

const itemSchema = zod.object({
  id: zod.string().optional(),
  version: zod.number().optional(),
  title: zod.string(),
  urls: urlsSchema,
  fields: zod
    .array(
      zod.object({
        purpose: zod.string().optional(),
        type: zod.string().optional(),
        value: zod.string().optional(),
        totp: zod.string().optional(),
      }),
    )
    .default([]),
});

export type OnePasswordItem = zod.infer<typeof itemSchema>;
export type OnePasswordItemSummary = zod.infer<typeof itemSummarySchema>;
export type OnePasswordField = 'username' | 'password' | 'one-time code';

async function runOp(args: string[], signal?: AbortSignal): Promise<unknown> {
  const {promise, resolve, reject} = Promise.withResolvers<string>();
  execFile(
    'op',
    [...args, '--format', 'json'],
    {
      signal,
      timeout: OP_TIMEOUT_MS,
      maxBuffer: 64 * 1024 * 1024,
      env: {
        ...process.env,
        // Desktop apps start servers without the PATH of the user's shell.
        PATH: [process.env['PATH'], '/opt/homebrew/bin', '/usr/local/bin']
          .filter(Boolean)
          .join(path.delimiter),
      },
    },
    (error, stdout, stderr) => {
      if (!error) {
        resolve(stdout);
      } else if (error.code === 'ENOENT') {
        reject(new Error('The 1Password CLI (op) is not installed.'));
      } else {
        // Never include stdout: it can hold secrets.
        reject(
          new Error(
            `1Password CLI failed: ${stderr.trim() || 'no answer, the request may be waiting for approval'}`,
          ),
        );
      }
    },
  );
  const output = await promise;
  try {
    return JSON.parse(output);
  } catch {
    // The parser's message would quote the output.
    throw new Error('1Password CLI returned invalid JSON.');
  }
}

export async function listLogins(
  signal?: AbortSignal,
): Promise<OnePasswordItemSummary[]> {
  return zod
    .array(itemSummarySchema)
    .parse(await runOp(['item', 'list', '--categories', 'Login'], signal));
}

export async function getItem(
  item: string,
  vault?: string,
  signal?: AbortSignal,
): Promise<OnePasswordItem> {
  if (item.startsWith('-') || vault?.startsWith('-')) {
    throw new Error('Item and vault names must not start with "-".');
  }
  const result = itemSchema.safeParse(
    await runOp(
      ['item', 'get', item, ...(vault ? ['--vault', vault] : [])],
      signal,
    ),
  );
  if (!result.success) {
    throw new Error('1Password CLI returned an item in an unknown format.');
  }
  return result.data;
}

export function fieldValue(
  item: OnePasswordItem,
  field: OnePasswordField,
): string {
  const value =
    field === 'one-time code'
      ? item.fields.find(candidate => candidate.type === 'OTP')?.totp
      : item.fields.find(
          candidate => candidate.purpose === field.toUpperCase(),
        )?.value;
  if (!value) {
    throw new Error(`The 1Password item "${item.title}" has no ${field}.`);
  }
  return value;
}

function isSingleHost(host: string): boolean {
  return (
    !host.includes('.') || host.startsWith('[') || /^[\d.]+$/.test(host)
  );
}

function isLoopback(host: string): boolean {
  return host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
}

/** Returns the host of a page that may receive credentials. */
export function credentialHost(url: string): string {
  const {protocol, hostname} = new URL(url);
  if (
    protocol !== 'https:' &&
    !(protocol === 'http:' && isLoopback(hostname))
  ) {
    throw new Error('Credentials are only filled on https pages.');
  }
  return hostname;
}

/**
 * Returns the registrable domain of a host, such as example.co.uk. Chrome
 * knows the public suffixes: it turns a cookie for one into a cookie for that
 * single host. The cookies are set in a separate, temporary context.
 */
export async function siteOf(browser: Browser, host: string): Promise<string> {
  if (isSingleHost(host)) {
    return host;
  }
  const labels = host.split('.');
  const suffixes = labels.map((_, index) => labels.slice(index).join('.'));
  const context = await browser.createBrowserContext();
  try {
    await context.setCookie(
      ...suffixes.map(suffix => ({
        name: 'site',
        value: '1',
        domain: `.${suffix}`,
        path: '/',
        secure: true,
      })),
    );
    const domains = new Set(
      (await context.cookies()).map(cookie => cookie.domain),
    );
    return suffixes.findLast(suffix => domains.has(`.${suffix}`)) ?? host;
  } finally {
    await context.close();
  }
}

/** Whether one of the websites saved in an item belongs to the site. */
export function belongsToSite(
  urls: ReadonlyArray<{href: string}>,
  site: string,
): boolean {
  return urls.some(({href}) => {
    const url = URL.parse(href.includes('://') ? href : `https://${href}`);
    if (!url) {
      return false;
    }
    return (
      url.hostname === site ||
      (!isSingleHost(site) && url.hostname.endsWith(`.${site}`))
    );
  });
}

/** A blocked sign-in form looks like a rejected password. */
export function assertCanSubmit(isWriteBlocking: boolean): void {
  if (isWriteBlocking) {
    throw new Error(
      'Write blocking is on, so this page cannot submit a sign-in form. Nothing was filled. Turn it off with set_write_blocking, sign in, then turn it on again.',
    );
  }
}
