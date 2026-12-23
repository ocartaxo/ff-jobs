# Rotina de Triagem e Acompanhamento — Rebase Jobs (Backend & Sistemas Distribuídos)

Use o servidor MCP `rebase-jobs` para executar a rotina abaixo em etapas, respeitando o limite de chamadas por minuto e **sem executar nenhuma ação de escrita antes da minha confirmação explícita** (exceto se eu passar instruções na seção "Atualizações manuais" no final).

## 1. Diagnóstico do meu pipeline atual
- Chame `minhas_vagas` e `minhas_skills`.
- Liste em uma tabela resumida apenas as vagas em etapas ativas (`guardada`, `aplicada`, `processo`, `oferta`), destacando:
  - Empresa e cargo (indicando se é do catálogo ou externa)
  - Etapa atual e data da última atualização
  - `proximo_passo`, `prazo` e `vez` (sinalize com alerta se `vez` for `minha` ou se houver prazo próximo/vencido)

## 2. Busca de novas vagas de Backend e Sistemas Distribuídos
- Chame `buscar_vagas` com:
  - `esconder_ocultas`: `true`
  - `nivel`: `["senior", "staff"]`
  - `skill`: `["java", "kotlin", "go", "kafka", "distributed-systems", "microservices", "kubernetes", "postgres", "redis", "aws"]` (máximo de 10 slugs por chamada)
  - `skills_modo`: `"ou"`
- Se quiser complementar com vagas mais voltadas a arquitetura/infra ou Python, faça no máximo uma segunda busca focada (ex.: `q: "distributed systems"` ou `skill: ["python", "system-design", "grpc", "observability", "docker", "terraform"]`).
- Descarte imediatamente vagas que já estejam em `minhas_vagas` ou que sejam claramente fora do escopo (ex.: foco predominante em frontend, mobile ou vendas).

## 3. Aprofundamento seletivo (economia de chamadas)
- Selecione apenas as **5 a 8 vagas mais promissoras** (priorizando stack core de backend/mensageria/sistemas distribuídos, clareza de faixa salarial e publicação recente).
- Chame `ver_vaga` apenas para essas selecionadas.
- Para cada vaga analisada, apresente uma tabela comparativa com:
  - `slug`, Empresa e Cargo
  - Match técnico (Alta / Média) com resumo em 1 linha das `skills_principais` e desafios de arquitetura/escala citados
  - Modelo de contratação e salário (se informado)
  - Link da vaga
  - Sugestão de ação (`acompanhar` como `guardada`, ou `ocultar` com justificativa)

## 4. Ações de atualização (aguardar confirmação)
- Se eu tiver preenchido a seção **Atualizações manuais** abaixo, execute primeiro as chamadas correspondentes (`acompanhar_vaga`, `ocultar_vaga`, `parar_de_acompanhar`, `adicionar_vaga_externa` ou `editar_vaga_externa`) e confirme o novo estado.
- Para as **novas vagas recomendadas** na etapa 3, **não** salve nem oculte ainda: apenas pergunte quais slugs devo acompanhar (e em qual etapa) ou ocultar, esperando minha resposta curta (ex.: *"salva 1 e 3, oculta 5"*).

---
**Atualizações manuais desta sessão (opcional):**
- (Ex.: Mudar `<slug>` para etapa `processo`, nota: "Entrevista técnica marcada para sexta", tipo: `entrevista`, vez: `minha`, prazo: `2026-12-26`)

