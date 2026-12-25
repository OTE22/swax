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
const SOUND = /\.(wav|mp3|m4a|ogg|oga|opus|flac|aac|wma|amr)$/i, VIDEO = /\.(mp4|mov|mkv|webm|avi|m4v|3gp)$/i;
const kindOf = (name) => (/\.(png|jpe?g|gif|webp)$/i.test(name) ? 'image' : SOUND.test(name) ? 'sound' : VIDEO.test(name) ? 'video' : 'code');

/** What the model is told about a recording or a video: it gets no sound, but swax can search with it. */
function aboutMedia(name, file, kind) {
  const what = kind === 'video' ? 'video' : 'recording';
  return `The user attached the ${what} "${name}". You can't ${kind === 'video' ? 'watch or hear' : 'hear'} it yourself, and there is no transcript, so don't guess what is in it. `
    + `Use search_meaning with file="${file}" to find the code, texts, chats and pictures about the same thing, `
    + `or with a query and kinds=["${kind === 'video' ? 'videos' : 'sound'}"] to find the moment something comes up in it.`;
}

function readPrompt(saved) {
  const chips = [];
  const text = saved
    .replace(/<file uri="([^"]*)">\n[\s\S]*?\n<\/file>\n*/g, (_, uri) => { { const name = uri.split(/[\\/]/).pop(); chips.push({ kind: kindOf(name), name }); } return ''; })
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
  return String(text).replace(/ Set a new one with \/provider connect\./, ' Set up a new one.').replace(/\/list free\b/g, '/list');
}

module.exports = { aboutMedia, draftOf, kindOf, inEditorWords, promptBlocks, readPrompt, titleOf, relative };
