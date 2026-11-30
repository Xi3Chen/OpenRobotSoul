package main

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// speechEmitter receives each newly completed spoken sentence while a decision
// is still being generated. The host starts TTS from these sentences; the final
// decision line is unchanged.
type speechEmitter func(string)

type speechKey struct{}

// replySpeaker watches one accumulated model response. Feed is given the full
// text so far, not a delta. Only the top-level reply of a complete, clarify or
// reject decision is spoken. Action plans and rationales stay silent.
type replySpeaker struct {
	emit    speechEmitter
	sent    int
	emitted bool
}

func (s *replySpeaker) Feed(accumulated string) {
	if s == nil || s.emit == nil {
		return
	}
	kind, reply, closed := spokenReply(accumulated)
	if !spokenKind(kind) {
		return
	}
	sentences := readySentences(reply, closed)
	for s.sent < len(sentences) {
		text := strings.TrimSpace(sentences[s.sent])
		s.sent++
		if !speakableSentence(text) {
			continue
		}
		s.emitted = true
		s.emit(text)
	}
}

func (s *replySpeaker) spoken() bool {
	return s != nil && s.emitted
}

func spokenKind(kind string) bool {
	switch kind {
	case "complete", "clarify", "reject":
		return true
	default:
		return false
	}
}

func speakableSentence(text string) bool {
	for _, r := range text {
		if !unicode.IsSpace(r) && !unicode.IsPunct(r) && !unicode.IsSymbol(r) {
			return true
		}
	}
	return false
}

func isSentenceEnd(r rune) bool {
	switch r {
	case '。', '！', '？', '!', '?', '；', ';', '…', '\n':
		return true
	default:
		return false
	}
}

// readySentences returns every sentence that is safe to speak. A trailing
// fragment is included only after the reply string has closed, so the last
// sentence is not held until the rest of the JSON object finishes. An ASCII
// period ends a sentence only when it is not the decimal point of a number
// and another character (or the closing quote) has already arrived.
func readySentences(reply string, closed bool) []string {
	var sentences []string
	var current strings.Builder
	runes := []rune(reply)
	for i, r := range runes {
		current.WriteRune(r)
		end := isSentenceEnd(r)
		if r == '.' {
			nextDigit := i+1 < len(runes) && runes[i+1] >= '0' && runes[i+1] <= '9'
			end = !nextDigit && (closed || i+1 < len(runes))
		}
		if end {
			if strings.TrimSpace(current.String()) != "" {
				sentences = append(sentences, current.String())
			}
			current.Reset()
		}
	}
	if closed && strings.TrimSpace(current.String()) != "" {
		sentences = append(sentences, current.String())
	}
	return sentences
}

// spokenReply extracts the top-level kind and reply string from a partial JSON
// decision. replyClosed is true once the reply string's closing quote is seen.
func spokenReply(accumulated string) (kind, reply string, replyClosed bool) {
	depth := 0
	inString := false
	escape := false
	readingKey := false
	expectValue := false
	capturingKind := false
	capturingReply := false
	var key strings.Builder
	var kindBuf strings.Builder
	var replyBuf strings.Builder
	currentKey := ""
	hex := make([]byte, 0, 4)
	readingHex := false

	write := func(r rune) {
		if readingKey {
			key.WriteRune(r)
		}
		if capturingKind {
			kindBuf.WriteRune(r)
		}
		if capturingReply {
			replyBuf.WriteRune(r)
		}
	}

	for i := 0; i < len(accumulated); {
		r, size := utf8.DecodeRuneInString(accumulated[i:])
		if r == utf8.RuneError && size == 1 {
			// A partial UTF-8 sequence at the end of the buffer is completed
			// by a later chunk. Do not treat those bytes as text.
			if i+size >= len(accumulated) {
				break
			}
		}
		i += size
		if inString {
			if readingHex {
				if !isHex(r) || len(hex) >= 4 {
					readingHex = false
					continue
				}
				hex = append(hex, byte(r))
				if len(hex) == 4 {
					readingHex = false
					write(hexRune(hex))
					hex = hex[:0]
				}
				continue
			}
			if escape {
				escape = false
				if r == 'u' {
					readingHex = true
					hex = hex[:0]
					continue
				}
				write(unescape(r))
				continue
			}
			if r == '\\' {
				escape = true
				continue
			}
			if r == '"' {
				inString = false
				if readingKey {
					currentKey = key.String()
					key.Reset()
					readingKey = false
				}
				if capturingKind {
					kind = kindBuf.String()
					kindBuf.Reset()
					capturingKind = false
				}
				if capturingReply {
					replyClosed = true
					capturingReply = false
				}
				continue
			}
			write(r)
			continue
		}
		switch r {
		case '{', '[':
			depth++
			expectValue = false
		case '}', ']':
			if depth > 0 {
				depth--
			}
			expectValue = false
			currentKey = ""
		case '"':
			inString = true
			if depth == 1 && !expectValue {
				readingKey = true
				key.Reset()
			} else if depth == 1 && expectValue && currentKey == "kind" && kind == "" {
				capturingKind = true
			} else if depth == 1 && expectValue && currentKey == "reply" && !replyClosed {
				capturingReply = true
			}
			expectValue = false
		case ':':
			if depth == 1 {
				expectValue = true
			}
		case ',':
			expectValue = false
			currentKey = ""
		}
	}
	return kind, replyBuf.String(), replyClosed
}

func isHex(r rune) bool {
	return (r >= '0' && r <= '9') || (r >= 'a' && r <= 'f') || (r >= 'A' && r <= 'F')
}

func hexRune(hex []byte) rune {
	var value rune
	for _, digit := range hex {
		value *= 16
		switch {
		case digit >= '0' && digit <= '9':
			value += rune(digit - '0')
		case digit >= 'a' && digit <= 'f':
			value += rune(digit-'a') + 10
		default:
			value += rune(digit-'A') + 10
		}
	}
	return value
}

func unescape(r rune) rune {
	switch r {
	case 'n':
		return '\n'
	case 'r':
		return '\r'
	case 't':
		return '\t'
	case 'b':
		return '\b'
	case 'f':
		return '\f'
	default:
		return r
	}
}
