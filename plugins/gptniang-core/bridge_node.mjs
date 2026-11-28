#!/usr/bin/env node
// Minimal adapter to the canonical group bounded-context helper.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const PROJECT_ROOT = path.resolve(String.raw`C:\dev\Nai`);
const MAX_INPUT = 64 * 1024;
const ROUTE_RE = /^[A-Za-z0-9._-]{1,64}$/;
const fail = status => { process.stdout.write(`${JSON.stringify({ status: 'unavailable', reason: status })}\n`); process.exitCode = 2; };

try {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += Buffer.byteLength(chunk);
    if (size > MAX_INPUT) throw new Error('input_too_large');
    chunks.push(chunk);
  }
  const input = JSON.parse(chunks.join(''));
  if (!input || input.operation !== 'group_context' || path.resolve(String(input.project_root ?? '')) !== PROJECT_ROOT
      || typeof input.route !== 'string' || !ROUTE_RE.test(input.route)
      || typeof input.query !== 'string' || !input.query.trim() || input.query.length > 512
      || !Array.isArray(input.messages) || input.messages.length > 6) throw new Error('arguments_invalid');
  const history = input.messages.map(item => {
    if (!item || typeof item !== 'object' || Array.isArray(item)
        || Object.keys(item).some(key => !['role', 'content', 'speaker'].includes(key))
        || !['user', 'assistant'].includes(item.role) || typeof item.content !== 'string'
        || item.content.length > 6000 || item.speaker !== undefined && (typeof item.speaker !== 'string' || item.speaker.length > 80)) {
      throw new Error('message_invalid');
    }
    return { role: item.role, content: item.content };
  });
  const helperPath = path.join(PROJECT_ROOT, 'tools', 'companion-runtime', 'companion_participation.mjs');
  const helperStat = fs.lstatSync(helperPath);
  if (!helperStat.isFile() || helperStat.isSymbolicLink() || fs.realpathSync(helperPath) !== helperPath) throw new Error('helper_unavailable');
  const { buildBoundedContext } = await import(pathToFileURL(helperPath).href);
  const result = buildBoundedContext({ history, currentMessage: { role: 'user', content: input.query },
    maxMessages: 7, maxChars: 12000 });
  if (result.status !== 'ok') throw new Error('context_unavailable');
  process.stdout.write(`${JSON.stringify({ status: 'ok', route: input.route, messages: result.messages,
    message_count: result.messageCount, char_count: result.charCount,
    omitted_history_messages: result.omittedHistoryMessages })}\n`);
} catch (error) {
  fail(['input_too_large', 'arguments_invalid', 'message_invalid', 'helper_unavailable', 'context_unavailable'].includes(error?.message)
    ? error.message : 'context_unavailable');
}
