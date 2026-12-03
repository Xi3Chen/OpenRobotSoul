package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"strings"
	"time"

	"github.com/sipeed/picoclaw/pkg/agent"
	"github.com/sipeed/picoclaw/pkg/config"
	"github.com/sipeed/picoclaw/pkg/providers"
)

type codedError struct{ Code, Message string }

func (e *codedError) Error() string { return e.Message }

type llmSettings struct {
	Provider         string `json:"provider"`
	BaseURL          string `json:"base_url"`
	Model            string `json:"model"`
	APIMethod        string `json:"api_method"`
	ContextWindow    int    `json:"context_window"`
	SummaryMaxTokens int    `json:"summary_max_tokens"`
	ThinkingLevel    string `json:"thinking_level"`
	TimeoutSeconds   int    `json:"timeout_seconds"`
	APIKey           string `json:"api_key"`
}

const (
	defaultContextWindow    = 32768
	defaultSummaryMaxTokens = 4096
	defaultAPIMethod        = "chat/completions"
	defaultThinkingLevel    = "off"
	miniMaxFlashModel       = "minimax-m31-flash"
)

type dialogueOptions struct {
	ProviderName     string
	APIMethod        string
	ContextWindow    int
	SummaryMaxTokens int
	ThinkingLevel    string
}

func loadProvider(path string) (providers.LLMProvider, string, time.Duration, dialogueOptions, error) {
	content, err := os.ReadFile(path)
	if err != nil {
		return nil, "", 0, dialogueOptions{}, fmt.Errorf("read LLM configuration: %w", err)
	}
	var settings llmSettings
	if err = json.Unmarshal(content, &settings); err != nil {
		return nil, "", 0, dialogueOptions{}, fmt.Errorf("invalid LLM configuration: %w", err)
	}
	if settings.APIMethod == "" {
		settings.APIMethod = defaultAPIMethod
	}
	settings.APIMethod = strings.TrimPrefix(strings.TrimSpace(settings.APIMethod), "/")
	if settings.APIMethod != defaultAPIMethod {
		return nil, "", 0, dialogueOptions{}, fmt.Errorf("unsupported api_method %q; only %q is supported", settings.APIMethod, defaultAPIMethod)
	}
	if settings.ContextWindow == 0 {
		settings.ContextWindow = defaultContextWindow
	}
	if settings.ContextWindow < 1024 || settings.ContextWindow > 1000000 {
		return nil, "", 0, dialogueOptions{}, errors.New("context_window must be between 1024 and 1000000")
	}
	if settings.SummaryMaxTokens == 0 {
		settings.SummaryMaxTokens = defaultSummaryMaxTokens
	}
	if settings.SummaryMaxTokens < 256 || settings.SummaryMaxTokens > 32768 {
		return nil, "", 0, dialogueOptions{}, errors.New("summary_max_tokens must be between 256 and 32768")
	}
	if settings.SummaryMaxTokens >= settings.ContextWindow {
		return nil, "", 0, dialogueOptions{}, errors.New("summary_max_tokens must be smaller than context_window")
	}
	settings.ThinkingLevel = strings.ToLower(strings.TrimSpace(settings.ThinkingLevel))
	if settings.ThinkingLevel == "" {
		settings.ThinkingLevel = defaultThinkingLevel
	}
	switch settings.ThinkingLevel {
	case "off", "low", "medium", "high", "xhigh", "adaptive":
	default:
		return nil, "", 0, dialogueOptions{}, fmt.Errorf("unsupported thinking_level %q", settings.ThinkingLevel)
	}
	if settings.TimeoutSeconds == 0 {
		settings.TimeoutSeconds = 30
	}
	if settings.TimeoutSeconds < 1 || settings.TimeoutSeconds > 180 {
		return nil, "", 0, dialogueOptions{}, errors.New("timeout_seconds must be between 1 and 180")
	}
	settings.Model = strings.TrimSpace(settings.Model)
	if settings.Model == "" {
		return nil, "", 0, dialogueOptions{}, errors.New("LLM model is required")
	}
	providerName := strings.ToLower(strings.TrimSpace(settings.Provider))
	if providerName == "" || providerName == "openai-compatible" {
		providerName = "openai"
	}
	// The dialogue process uses exactly this provider/config snapshot. Model
	// changes require a controlled process restart; no fallback or CLI provider.
	switch providerName {
	case "openai", "anthropic", "gemini", "ollama", "deepseek", "openrouter", "groq", "zhipu", "qwen":
	default:
		return nil, "", 0, dialogueOptions{}, fmt.Errorf("unsupported dialogue provider %q", providerName)
	}
	modelConfig := &config.ModelConfig{
		ModelName: "dialogue", Provider: providerName, Model: settings.Model,
		APIBase: strings.TrimRight(settings.BaseURL, "/"), RequestTimeout: settings.TimeoutSeconds,
		APIKeys: config.SimpleSecureStrings(settings.APIKey), ThinkingLevel: settings.ThinkingLevel,
	}
	// Apply the model's wire controls to decision, review and summary requests.
	if settings.ThinkingLevel == "off" {
		if providerName == "openai" && settings.Model == miniMaxFlashModel {
			modelConfig.ExtraBody = map[string]any{
				"reasoning_effort":      "low",
				"thinking_token_budget": 0,
				"include_reasoning":     false,
			}
		} else {
			modelConfig.ExtraBody = map[string]any{"thinking": map[string]any{"type": "disabled"}}
		}
	}
	provider, model, err := providers.CreateProviderFromConfig(modelConfig)
	return provider, model, time.Duration(settings.TimeoutSeconds) * time.Second, dialogueOptions{
		ProviderName: providerName, APIMethod: settings.APIMethod, ContextWindow: settings.ContextWindow,
		SummaryMaxTokens: settings.SummaryMaxTokens, ThinkingLevel: settings.ThinkingLevel,
	}, err
}

// Intentionally implements only LLMProvider. Optional streaming, search and
// stateful provider interfaces cannot bypass the checks in Chat. Decision
// calls still read a streaming provider internally so a completed reply
// sentence can be spoken before the final JSON object is validated.
type guardedProvider struct {
	inner  providers.LLMProvider
	store  *ledger
	budget int
}

func (p *guardedProvider) GetDefaultModel() string { return p.inner.GetDefaultModel() }

func (p *guardedProvider) Chat(ctx context.Context, messages []providers.Message, tools []providers.ToolDefinition, model string, options map[string]any) (*providers.LLMResponse, error) {
	purpose, _ := ctx.Value(purposeKey{}).(callPurpose)
	if purpose == "" {
		purpose = purposeDecision
	}
	gate := gateFrom(ctx)
	deny := func(err error) (*providers.LLMResponse, error) {
		if purpose == purposeDecision {
			gate.fail(err)
		}
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return deny(err)
	}
	if err := p.store.Health(); err != nil {
		return deny(err)
	}
	if len(tools) != 0 {
		return deny(&codedError{"tools_forbidden", "dialogue tools must be empty"})
	}
	if purpose == purposeDecision {
		if err := gate.verify(messages); err != nil {
			return deny(err)
		}
	}
	reserve := 1024
	if v, ok := options["max_tokens"].(int); ok && v > 0 {
		reserve = v
	}
	tokens := reserve
	for _, message := range messages {
		tokens += agent.EstimateMessageTokens(message)
	}
	if tokens > p.budget {
		return deny(&codedError{"context_budget", "complete dialogue context exceeds the model budget; history was retained"})
	}
	response, err := p.complete(ctx, messages, model, options, purpose)
	if err != nil {
		return deny(err)
	}
	if err = ctx.Err(); err != nil {
		return deny(err)
	}
	if err = p.store.Health(); err != nil {
		return deny(err)
	}
	if response == nil {
		if purpose == purposeSummary {
			return nil, nil
		}
		return deny(errors.New("provider returned no response"))
	}
	if len(response.ToolCalls) != 0 {
		return deny(&codedError{"tools_forbidden", "model returned an unexpected tool call"})
	}
	if (response.FinishReason == "length" || response.FinishReason == "max_tokens") && purpose != purposeSummary {
		return deny(&codedError{"incomplete_response", "model response exceeded its output budget"})
	}
	if model == miniMaxFlashModel {
		response.Content = miniMaxVisibleContent(response.Content)
	}
	if purpose == purposeDecision {
		if _, err = parseDecision(response.Content); err != nil {
			return deny(err)
		}
	} else if purpose == purposeReview {
		if _, err = parseReview(response.Content); err != nil {
			return deny(err)
		}
	}
	return response, nil
}

// complete prefers a streaming read for decision calls. Sentences are emitted
// through the context speech hook as soon as they close. A stream that fails
// before any sentence was spoken falls back to one ordinary request. A stream
// that already spoke does not retry, because a second answer would talk over
// the first.
func (p *guardedProvider) complete(ctx context.Context, messages []providers.Message, model string, options map[string]any, purpose callPurpose) (*providers.LLMResponse, error) {
	cloned := cloneMessages(messages)
	emitter, _ := ctx.Value(speechKey{}).(speechEmitter)
	streamer, canStream := p.inner.(providers.StreamingProvider)
	if purpose == purposeDecision && canStream && emitter != nil {
		speaker := &replySpeaker{emit: emitter}
		response, err := streamer.ChatStream(ctx, cloned, nil, model, options, func(accumulated string) {
			if model == miniMaxFlashModel {
				accumulated = miniMaxVisibleContent(accumulated)
			}
			speaker.Feed(accumulated)
		})
		if err != nil && !speaker.spoken() {
			return p.inner.Chat(ctx, cloneMessages(messages), nil, model, options)
		}
		return response, err
	}
	return p.inner.Chat(ctx, cloned, nil, model, options)
}

// The MiniMax endpoint can prefix content with an inline thinking block even
// when its reasoning token budget is zero. Only strip a leading block.
func miniMaxVisibleContent(content string) string {
	const open, close = "<mm:think>", "</mm:think>"
	text := strings.TrimSpace(content)
	if strings.HasPrefix(text, open) {
		_, answer, complete := strings.Cut(text[len(open):], close)
		if !complete {
			return ""
		}
		return strings.TrimSpace(answer)
	}
	if strings.HasPrefix(open, text) || strings.HasPrefix(close, text) {
		return ""
	}
	return strings.TrimSpace(strings.TrimPrefix(text, close))
}

func parseObject(content string) (map[string]any, error) {
	var result map[string]any
	if err := json.Unmarshal([]byte(strings.TrimSpace(content)), &result); err != nil || result == nil {
		return nil, &codedError{"invalid_response", "model must return one JSON object"}
	}
	if calls, exists := result["tool_calls"]; exists && calls != nil {
		if a, ok := calls.([]any); !ok || len(a) != 0 {
			return nil, &codedError{"tools_forbidden", "model JSON contains an unexpected tool call"}
		}
	}
	return result, nil
}

func nonemptyString(value any) bool { s, ok := value.(string); return ok && strings.TrimSpace(s) != "" }

func parseDecision(content string) (map[string]any, error) {
	r, err := parseObject(content)
	if err != nil {
		return nil, err
	}
	if kind, ok := r["kind"].(string); ok {
		valid := false
		switch kind {
		case "act":
			steps, ok := r["steps"].([]any)
			valid = ok && len(steps) > 0 && len(steps) <= 32
		case "run_rule":
			_, valid = r["rule"].(map[string]any)
		case "wait":
			_, valid = r["wait"].(map[string]any)
		case "complete", "clarify":
			valid = nonemptyString(r["reply"])
		case "reject":
			valid = nonemptyString(r["reason"]) || nonemptyString(r["reply"])
		case "coding_task":
			valid = nonemptyString(r["coding_task"])
		}
		if !valid {
			return nil, &codedError{"invalid_response", "model returned an invalid decision kind or required fields"}
		}
		return r, nil
	}
	if r["rejected"] == true || nonemptyString(r["coding_task"]) {
		return r, nil
	}
	if nonemptyString(r["skill"]) {
		if _, ok := r["parameters"].(map[string]any); ok {
			return r, nil
		}
	}
	if plan, ok := r["plan"].([]any); ok && len(plan) > 0 && len(plan) <= 32 {
		return r, nil
	}
	return nil, &codedError{"invalid_response", "model did not return a supported decision"}
}

func parseReview(content string) (map[string]any, error) {
	r, err := parseObject(content)
	if err != nil {
		return nil, err
	}
	switch r["verdict"] {
	case "pass", "needs_evidence", "allow", "deny", "uncertain":
	default:
		return nil, &codedError{"invalid_response", "review verdict must be pass, needs_evidence or deny"}
	}
	if !nonemptyString(r["rationale"]) {
		return nil, &codedError{"invalid_response", "review rationale is required"}
	}
	if r["verdict"] == "needs_evidence" {
		requirements, ok := r["evidence_requirements"].([]any)
		if !ok || len(requirements) == 0 {
			return nil, &codedError{"invalid_response", "needs_evidence requires explicit evidence_requirements"}
		}
		for _, raw := range requirements {
			item, ok := raw.(map[string]any)
			if !ok || !nonemptyString(item["direction"]) || !finiteNumber(item["quantity"]) || !finiteNumber(item["range_m"]) || !finiteNumber(item["valid_for_seconds"]) {
				return nil, &codedError{"invalid_response", "evidence requirements need direction, quantity, range_m and valid_for_seconds"}
			}
		}
	}
	return r, nil
}

func finiteNumber(value any) bool {
	number, ok := value.(float64)
	return ok && !math.IsNaN(number) && !math.IsInf(number, 0)
}

// This explicit opt-in provider is for local protocol and recovery tests.
// A JSON decision in text is echoed; ordinary text yields a complete reply.
// It is never selected as a fallback for unavailable production credentials.
type fakeProvider struct{}

func (fakeProvider) GetDefaultModel() string { return "explicit-test-provider" }
func (fakeProvider) Chat(ctx context.Context, messages []providers.Message, _ []providers.ToolDefinition, _ string, _ map[string]any) (*providers.LLMResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	purpose, _ := ctx.Value(purposeKey{}).(callPurpose)
	if purpose == purposeSummary {
		return &providers.LLMResponse{Content: "Completed dialogue turns are archived in the durable journal. Preserve current task feedback as authoritative.", FinishReason: "stop"}, nil
	}
	if purpose == purposeReview {
		return &providers.LLMResponse{Content: `{"verdict":"uncertain","rationale":"Explicit test provider does not authorize physical actions"}`, FinishReason: "stop"}, nil
	}
	text := messages[len(messages)-1].Content
	var input struct {
		Text string `json:"text"`
	}
	if json.Unmarshal([]byte(text), &input) == nil {
		text = input.Text
	}
	if text == "__tool_call__" {
		return &providers.LLMResponse{ToolCalls: []providers.ToolCall{{ID: "forbidden", Name: "exec"}}}, nil
	}
	if text == "__wait_for_cancel__" {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	if _, err := parseDecision(text); err == nil {
		return &providers.LLMResponse{Content: text, FinishReason: "stop"}, nil
	}
	content, _ := json.Marshal(map[string]any{"kind": "complete", "reply": text, "history_messages": len(messages) - 2})
	return &providers.LLMResponse{Content: string(content), FinishReason: "stop"}, nil
}
