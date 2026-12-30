package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"testing"
	"time"

	"github.com/docker/mcp-gateway/pkg/catalog"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Compiled inside the pinned gateway test package. Run discovery through its
// real middleware, including namespace rewriting and resource integrity checks.
func TestFigmaSkillDiscovery(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	g := NewGateway(Config{}, nil)
	g.configuration = Configuration{
		serverNames: []string{"figma-review", "second-provider"},
		servers:     map[string]catalog.Server{},
	}
	opt := &mcp.ServerOptions{}
	middleware := g.configureSkills(opt, "figma-review,second-provider", true)
	g.mcpServer = mcp.NewServer(&mcp.Implementation{Name: "gateway", Version: "test"}, opt)
	g.mcpServer.AddReceivingMiddleware(middleware)
	ct, st := mcp.NewInMemoryTransports()
	ss, err := g.mcpServer.Connect(ctx, st, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ss.Close()
	hc := &http.Client{Transport: testSkillsRoundTripper(func(r *http.Request) (*http.Response, error) {
		req := r.Clone(r.Context())
		req.Header.Set("Authorization", "Bearer fixture-only-token")
		return http.DefaultTransport.RoundTrip(req)
	})}
	for _, name := range g.configuration.ServerNames() {
		g.configuration.servers[name] = catalog.Server{Image: "fixture"}
		client := mcp.NewClient(&mcp.Implementation{Name: name, Version: "test"}, nil)
		upstream, err := client.Connect(ctx, &mcp.StreamableClientTransport{
			Endpoint: "http://127.0.0.1:18283/mcp", HTTPClient: hc,
		}, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer upstream.Close()
		getter := &clientGetter{client: &skillsTestClient{session: upstream}}
		getter.once.Do(func() {})
		g.clientPool.keptClients[clientKey{serverName: name, session: ss}] = keptClient{Getter: getter}
	}
	client := mcp.NewClient(&mcp.Implementation{Name: "fixture", Version: "test"}, nil)
	session, err := client.Connect(ctx, ct, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()
	list, err := session.GatewaySkillsList(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	var entries []struct {
		URI         string
		Frontmatter struct{ Name string }
		Resources   []struct {
			URI, Digest string
			Size        int
		}
	}
	if err := json.Unmarshal((*list)["skills"], &entries); err != nil || len(entries) != 2 || entries[0].URI == entries[1].URI {
		t.Fatalf("expected two separately namespaced skills: %v", err)
	}
	for _, skill := range entries {
		if skill.Frontmatter.Name != "ok-figma-ui-fidelity-delivery" || len(skill.Resources) != 6 {
			t.Fatal("incomplete skill")
		}
		result, err := session.GatewaySkillsGet(ctx, &mcp.GatewaySkillsParams{URI: skill.URI})
		if err != nil || (*result)["skill"] == nil {
			t.Fatalf("skills/get: %v", err)
		}
		for _, file := range skill.Resources {
			data, err := session.ReadResource(ctx, &mcp.ReadResourceParams{URI: file.URI})
			if err != nil || len(data.Contents) != 1 {
				t.Fatalf("resources/read: %v", err)
			}
			content := data.Contents[0]
			if content.URI != file.URI || len(content.Text) != file.Size || fmt.Sprintf("sha256:%x", sha256.Sum256([]byte(content.Text))) != file.Digest {
				t.Fatal("resource identity or bytes changed")
			}
		}
	}
}
