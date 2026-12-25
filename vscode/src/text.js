// Turning what the user attaches into a prompt, and a saved prompt back into what the user saw.
'use strict';
const path = require('node:path');

const IMAGE_REF = /@"([^"\n]*[\\/]swax-images[\\/]([^"\\/\n]+))"/g;

/** ACP prompt blocks for a message. `files`: [{uri, text}] code sent along; `images`: saved image paths. */
function promptBlocks(text, files = [], images = []) {
  const refs = images.map((p) => `@"${p}"`).join('\n');
  return [
    ...files.map((f) => ({ type: 'resource', resource: { uri: f.uri, text: f.text } })),
    { type: 'text', text: [text, refs].filter(Boolean).join('\n\n') },
  ];
}

/** Waiting messages, put together again as one draft for the message box, with everything attached to them. */
function draftOf(messages) {
  return {
    text: messages.map((m) => m.text).filter(Boolean).join('\n\n'),
    files: messages.flatMap((m) => m.files || []), images: messages.flatMap((m) => m.images || []),
  };
}

/** {text, chips} of a message from a saved session. */
function readPrompt(saved) {
  const chips = [];
  const text = saved
    .replace(/<file uri="([^"]*)">\n[\s\S]*?\n<\/file>\n*/g, (_, uri) => { chips.push({ kind: 'code', name: uri.split(/[\\/]/).pop() }); return ''; })
    .replace(IMAGE_REF, (_, p, name) => { chips.push({ kind: 'image', name }); return ''; })
    .trim();
  return { text, chips };
}

function titleOf(text) {
  const line = (text.split('\n').find((l) => l.trim()) || 'New chat').trim();
  return line.length > 60 ? line.slice(0, 59).trimEnd() + '…' : line;
}

/** Path for the screen: inside the folder relative, with forward slashes. */
function relative(root, p) {
  const r = path.relative(root, p);
  return (r && !r.startsWith('..') && !path.isAbsolute(r) ? r : p).replace(/\\/g, '/');
}

/** swax's advice names terminal commands; here they have other names. */
function inEditorWords(text) {
  return String(text).replace(/ Set a new one with \/connect\./, ' Set up a new one.').replace(/\/model free\b/g, '/model');
}

module.exports = { draftOf, inEditorWords, promptBlocks, readPrompt, titleOf, relative };
