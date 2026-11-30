package main

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/sipeed/picoclaw/pkg/providers"
	"github.com/sipeed/picoclaw/pkg/session"
)

func TestSpokenReplyEmitsEachCompletedSentence(t *testing.T) {
	var got []string
	speaker := &replySpeaker{emit: func(text string) { got = append(got, text) }}
	speaker.Feed(`{"kind":"comp`)
	speaker.Feed(`{"kind":"complete","reply":"今天天气不错`)
	if len(got) != 0 {
		t.Fatalf("spoke a partial sentence: %v", got)
	}
	speaker.Feed(`{"kind":"complete","reply":"今天天气不错。我们去`)
	if strings.Join(got, "|") != "今天天气不错。" {
		t.Fatalf("first sentence = %v", got)
	}
	speaker.Feed(`{"kind":"complete","reply":"今天天气不错。我们去公园吧。","evaluator":"none"}`)
	if strings.Join(got, "|") != "今天天气不错。|我们去公园吧。" {
		t.Fatalf("sentences = %v", got)
	}
	speaker.Feed(`{"kind":"complete","reply":"今天天气不错。我们去公园吧。","evaluator":"none"}`)
	if len(got) != 2 {
		t.Fatalf("repeated the same sentences: %v", got)
	}
}

func TestSpokenReplyWaitsForKindAndSkipsActions(t *testing.T) {
	var got []string
	speaker := &replySpeaker{emit: func(text string) { got = append(got, text) }}
	speaker.Feed(`{"reply":"先不要说。","kind":"act","steps":[{"reply":"站起来。"}]}`)
	if len(got) != 0 {
		t.Fatalf("an action decision was spoken: %v", got)
	}
	speaker = &replySpeaker{emit: func(text string) { got = append(got, text) }}
	speaker.Feed(`{"reply":"请再说一次方向。","kind":`)
	if len(got) != 0 {
		t.Fatalf("spoke before kind was known: %v", got)
	}
	speaker.Feed(`{"reply":"请再说一次方向。","kind":"clarify"}`)
	if strings.Join(got, "") != "请再说一次方向。" {
		t.Fatalf("clarify = %v", got)
	}
}

func TestSpokenReplyDecodesEscapesAndKeepsDecimals(t *testing.T) {
	kind, reply, closed := spokenReply(`{"kind":"reject","reply":"他说\"你好\"。\n下一句 3.14 元"}`)
	if kind != "reject" || !closed {
		t.Fatalf("kind=%q closed=%v reply=%q", kind, closed, reply)
	}
	sentences := readySentences(reply, closed)
	if len(sentences) != 2 || strings.TrimSpace(sentences[0]) != `他说"你好"。` {
		t.Fatalf("decoded sentences = %#v from %q", sentences, reply)
	}
	if !strings.Contains(sentences[1], "3.14") {
		t.Fatalf("decimal was split: %#v", sentences)
	}
	kind, reply, closed = spokenReply(`{"kind":"complete","reply":"\u4f60\u597d。"}`)
	if kind != "complete" || !closed || reply != "你好。" {
		t.Fatalf("unicode reply = %q closed=%v kind=%q", reply, closed, kind)
	}
}

func TestGatewayStreamsSpokenSentencesBeforeTheDecision(t *testing.T) {
	content := `{"kind":"complete","reply":"今天天气不错。我们去公园吧。"}`
	provider := &chunkProvider{chunks: []string{
		`{"kind":"complete","reply":"今天天气不错。`,
		`我们去公园吧。"}`,
	}, content: content}
	g := testGateway(t, provider)
	var buf bytes.Buffer
	g.setOutput(&buf)
	key := session.BuildOpaqueSessionKey("voice/stream/conversation")
	response := callGateway(t, g, map[string]any{"id": "speech-turn", "type": "decide", "session_key": key, "text": "今天天气怎么样"})
	if response["reply"] != "今天天气不错。我们去公园吧。" {
		t.Fatalf("decision = %+v", response)
	}
	var sentences []string
	for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
		if line == "" {
			continue
		}
		var event map[string]any
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			t.Fatal(err)
		}
		if event["event"] != "speech" || event["id"] != "speech-turn" {
			t.Fatalf("unexpected event: %s", line)
		}
		sentences = append(sentences, event["text"].(string))
	}
	if strings.Join(sentences, "|") != "今天天气不错。|我们去公园吧。" {
		t.Fatalf("speech events = %v", sentences)
	}
}

func TestGatewayDoesNotSpeakAnActionPlan(t *testing.T) {
	content := `{"kind":"act","steps":[{"skill":"sport.stand_up","parameters":{}}],"rationale":"先站起来。"}`
	g := testGateway(t, &chunkProvider{chunks: []string{content}, content: content})
	var buf bytes.Buffer
	g.setOutput(&buf)
	key := session.BuildOpaqueSessionKey("voice/action/conversation")
	response := callGateway(t, g, map[string]any{"id": "action-turn", "type": "decide", "session_key": key, "text": "站起来"})
	if response["kind"] != "act" {
		t.Fatalf("decision = %+v", response)
	}
	if strings.TrimSpace(buf.String()) != "" {
		t.Fatalf("action plan produced speech: %s", buf.String())
	}
}

type chunkProvider struct {
	chunks  []string
	content string
}

func (*chunkProvider) GetDefaultModel() string { return "chunk-model" }

func (p *chunkProvider) Chat(context.Context, []providers.Message, []providers.ToolDefinition, string, map[string]any) (*providers.LLMResponse, error) {
	return &providers.LLMResponse{Content: p.content, FinishReason: "stop"}, nil
}

func (p *chunkProvider) ChatStream(_ context.Context, _ []providers.Message, _ []providers.ToolDefinition, _ string, _ map[string]any, onChunk func(string)) (*providers.LLMResponse, error) {
	acc := ""
	for _, chunk := range p.chunks {
		acc += chunk
		if onChunk != nil {
			onChunk(acc)
		}
	}
	return &providers.LLMResponse{Content: p.content, FinishReason: "stop"}, nil
}
