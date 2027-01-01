package commands

import (
	"encoding/json/v2"
	"regexp"
	"slices"
	"strings"

	"github.com/spf13/cobra"
	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/output"
)

type messageAccount struct {
	ID       int      `json:"id"`
	Name     string   `json:"name"`
	Provider string   `json:"provider"`
	Method   string   `json:"authorization_method"`
	Resource string   `json:"resource_ref"`
	Scopes   []string `json:"scopes"`
}

var messageID = regexp.MustCompile(`^[0-9]+$`)

func dmCmd(env *Env) *cobra.Command {
	cmd := group("dm", "Read and reply to X and Instagram direct messages. Find the sender's connection ID with treg connections ls.",
		"treg connections ls",
		"treg dm list 12 --inbound",
		"treg dm reply 12 --to 123456 --text 'Thanks for your message'")
	list := leaf("list <connection-id>", "Read X events or Instagram conversations. Use the connection ID from treg connections ls.",
		"treg dm list 12 --inbound",
		"treg dm list 12 --inbound --cursor NEXT_CURSOR")
	reply := leaf("reply <connection-id>", "Send one direct message to sender_id from the inbox. Instagram requires an inbound conversation within Meta's messaging window.",
		"treg dm reply 12 --to 123456 --text 'Thanks for your message'")
	var cursor, to, text string
	var inbound bool
	list.Flags().BoolVar(&inbound, "inbound", false, "return incoming messages on this page in a common JSON format")
	list.Flags().StringVar(&cursor, "cursor", "", "next X pagination token or Instagram after cursor")
	reply.Flags().StringVar(&to, "to", "", "X participant ID or Instagram-scoped sender ID from an inbound message")
	reply.Flags().StringVar(&text, "text", "", "reply text")
	for _, sub := range []*cobra.Command{list, reply} {
		sub.Args = cobra.ExactArgs(1)
		sub.Flags().String("page-id", "", "linked Facebook Page ID for Instagram via Facebook")
		sub.RunE = func(c *cobra.Command, args []string) error {
			id, err := intArg("connection-id", args[0])
			if err != nil || id <= 0 {
				return output.Fail("choose a positive connection ID from treg connections ls")
			}
			if c == reply && (!messageID.MatchString(to) || strings.TrimSpace(text) == "") {
				return output.Fail("reply requires a numeric --to and non-empty --text")
			}
			page, _ := c.Flags().GetString("page-id")
			r, err := env.do(env.Client(), api.Request{Path: "/connections"})
			if err != nil {
				return err
			}
			if r.Status != 200 {
				return registryFailure(r)
			}
			var accounts []messageAccount
			if err := json.Unmarshal(r.Body, &accounts); err != nil {
				return output.Fail("could not read connections")
			}
			for _, a := range accounts {
				if a.ID == id {
					req, err := a.messageRequest(page, cursor, to, text)
					if err != nil {
						return err
					}
					resp, err := env.do(env.Client(), req)
					if err != nil {
						return err
					}
					if inbound && resp.Status >= 200 && resp.Status < 300 {
						resp.Body, err = a.incoming(resp.Body)
						if err != nil {
							return err
						}
					}
					return env.Out.ShowCall(resp)
				}
			}
			return output.Fail("unknown connection %d in this team", id)
		}
		cmd.AddCommand(sub)
	}
	return cmd
}

func (a messageAccount) messageRequest(page, cursor, to, text string) (api.Request, error) {
	req := api.Request{Method: "GET"}
	var path, capability string
	var scopes []string
	var body any
	if a.Name == "" || strings.ContainsAny(a.Name, "/?#") || a.Resource == "" {
		return api.Request{}, output.Fail("verify the account on connection %d before messaging", a.ID)
	}
	switch a.Provider {
	case "x":
		if page != "" {
			return api.Request{}, output.Fail("--page-id only applies to Instagram via Facebook")
		}
		scopes = []string{"dm.read"}
		capability = "messages"
		path = "2/dm_events"
		req.Query = [][2]string{{"dm_event.fields", "id,event_type,text,sender_id,created_at,dm_conversation_id"}}
		if cursor != "" {
			req.Query = append(req.Query, [2]string{"pagination_token", cursor})
		}
		if to != "" {
			scopes = append(scopes, "dm.write")
			path = "2/dm_conversations/with/" + to + "/messages"
			body = map[string]string{"text": text}
		}
	case "instagram":
		sender := a.Resource
		switch a.Method {
		case "instagram-login":
			if page != "" || !messageID.MatchString(sender) {
				return api.Request{}, output.Fail("Instagram Login uses the connected professional account ID without --page-id")
			}
			capability = "manage"
			scopes = []string{"instagram_business_basic", "instagram_business_manage_messages"}
		case "facebook-page":
			if !messageID.MatchString(page) {
				return api.Request{}, output.Fail("supply the numeric --page-id linked to this Instagram connection")
			}
			sender = page
			capability = "page-messages"
			scopes = []string{"instagram_basic", "instagram_manage_messages", "pages_messaging"}
			req.Query = [][2]string{{"platform", "instagram"}}
		default:
			return api.Request{}, output.Fail("unknown Instagram authorization method")
		}
		path = sender + "/conversations"
		req.Query = append(req.Query, [2]string{"fields", "id,updated_time,participants,messages{id,from,to,message,created_time}"})
		if cursor != "" {
			req.Query = append(req.Query, [2]string{"after", cursor})
		}
		if to != "" {
			path = sender + "/messages"
			body = map[string]any{"recipient": map[string]string{"id": to}, "message": map[string]string{"text": text}}
		}
	default:
		return api.Request{}, output.Fail("choose an X or Instagram connection")
	}
	for _, scope := range scopes {
		if !slices.Contains(a.Scopes, scope) {
			return api.Request{}, output.Fail("missing %s. Reconnect with treg connections connect --provider %s --connection-id %d --capability %s", scope, a.Provider, a.ID, capability)
		}
	}
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return api.Request{}, err
		}
		req = api.Request{Method: "POST", Body: data, Header: jsonHeader}
	}
	req.Path = "/call/" + a.Name + "/" + path
	return req, nil
}

type inboxMessage struct {
	ID           string `json:"id"`
	Conversation string `json:"conversation_id"`
	Sender       string `json:"sender_id"`
	Text         string `json:"text"`
	Created      string `json:"created_at"`
}

func (a messageAccount) incoming(body []byte) ([]byte, error) {
	var page struct {
		Data []struct {
			ID           string `json:"id"`
			Type         string `json:"event_type"`
			Sender       string `json:"sender_id"`
			Conversation string `json:"dm_conversation_id"`
			Text         string `json:"text"`
			Created      string `json:"created_at"`
			Messages     struct {
				Data []struct {
					ID   string `json:"id"`
					From struct {
						ID string `json:"id"`
					} `json:"from"`
					Text    string `json:"message"`
					Created string `json:"created_time"`
				} `json:"data"`
			} `json:"messages"`
		} `json:"data"`
		Meta struct {
			Next  string `json:"next_token"`
			Count *int   `json:"result_count"`
		} `json:"meta"`
		Paging struct {
			Next    string `json:"next"`
			Cursors struct {
				After string `json:"after"`
			} `json:"cursors"`
		} `json:"paging"`
	}
	if err := json.Unmarshal(body, &page); err != nil || (page.Data == nil && (a.Provider != "x" || page.Meta.Count == nil || *page.Meta.Count != 0)) {
		return nil, output.Fail("could not read inbox data. Run without --inbound to inspect the provider response")
	}
	messages := []inboxMessage{}
	add := func(m inboxMessage) {
		if m.ID != "" && m.Sender != "" && m.Sender != a.Resource {
			messages = append(messages, m)
		}
	}
	for _, item := range page.Data {
		if a.Provider == "x" {
			if item.Type == "MessageCreate" {
				add(inboxMessage{item.ID, item.Conversation, item.Sender, item.Text, item.Created})
			}
		} else {
			for _, m := range item.Messages.Data {
				add(inboxMessage{m.ID, item.ID, m.From.ID, m.Text, m.Created})
			}
		}
	}
	next := page.Meta.Next
	if a.Provider == "instagram" && page.Paging.Next != "" {
		next = page.Paging.Cursors.After
	}
	return json.Marshal(map[string]any{"messages": messages, "next_cursor": next, "connection_id": a.ID, "provider": a.Provider})
}
