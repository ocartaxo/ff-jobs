# FF-Jobs (FastForward Jobs)

Fluxo automatizado com agentes de IA para triagem de vagas remotas internacionais e geração de currículos sob medida utilizando o servidor **MCP do Rebase Jobs**.

O objetivo do projeto é eliminar o trabalho repetitivo de filtrar anúncios, adaptar o currículo para cada oportunidade e manter o funil de candidaturas atualizado.

---

## Estrutura do Repositório

```text
ff-jobs/
├── .agents/                  # Configurações e definições dos agentes
├── prompts/
│   ├── rebase-triagem.md     # Prompt para busca, filtragem e triagem de vagas no Rebase Jobs
│   └── gerar-cv.md           # Prompt para geração de currículo adaptado aos requisitos da vaga
└── README.md
```

---

## Pré-requisitos

1. **Conta no Rebase Jobs**: Acesse o [Rebase Jobs](https://rebasedev.com.br/jobs) usando sua conta do LinkedIn.
2. **Aceite de acesso**: Aceite os e-mails de novidades em `https://rebasedev.com.br/jobs/perfil/aceite` (obrigatório para liberar o acesso à API e ao MCP; sem o aceite, as chamadas retornam `403 forbidden`).
3. **Cliente MCP**: Um cliente ou agente compatível com MCP via Streamable HTTP (como Claude Code, Claude, ChatGPT ou agentes configurados em `.agents/`).

---

## Configuração do MCP

Conecte seu cliente ao servidor MCP do Rebase Jobs:

- **Endpoint MCP (Streamable HTTP):** `https://rebasedev.com.br/mcp`

### Autenticação
- **OAuth 2.1 (Recomendado):** Clientes compatíveis (Claude Code, claude.ai, ChatGPT) conectam diretamente via descoberta automática (`/.well-known/oauth-protected-resource/mcp`), sem precisar gerenciar token manual.
- **Token Pessoal (Alternativo):** Caso use um cliente que exija cabeçalho fixo, gere um token em `https://rebasedev.com.br/jobs/perfil/agentes` e envie em:
  ```http
  Authorization: Bearer <seu_token>
  ```

---

## Fluxo de Uso

### 1. Triagem de Vagas (`prompts/rebase-triagem.md`)
Execute o agente utilizando o prompt de triagem para consultar o catálogo do Rebase Jobs via MCP:
- Consulta suas skills cadastradas (`minhas_skills`) e busca vagas compatíveis (`buscar_vagas` e `ver_vaga`).
- Oculta oportunidades fora do perfil (`ocultar_vaga`).
- Salva as vagas selecionadas na sua lista de acompanhamento (`acompanhar_vaga`).

### 2. Geração de Currículo (`prompts/gerar-cv.md`)
Com a vaga escolhida em mãos, utilize o prompt de geração de CV:
- Analisa a descrição e as `skills_principais` da vaga.
- Adapta o conteúdo do seu currículo destacando experiências e palavras-chave mais aderentes à oportunidade.

### 3. Candidatura e Acompanhamento
- Realize a candidatura utilizando o link oficial da vaga (`apply_url`).
- Atualize o status da vaga para `aplicada` no Rebase Jobs via MCP (`acompanhar_vaga`), podendo registrar notas no histórico, próximos passos e a versão do CV enviada.

---

## Notas Técnicas

- **Rate Limit:** O Rebase Jobs limita o uso a **60 requisições por minuto** por conta. Em caso de excesso (`429 rate_limited`), respeite o cabeçalho `Retry-After`.
- **Privacidade:** As ações de acompanhamento, ocultação e notas alteram exclusivamente os dados da conta autenticada.