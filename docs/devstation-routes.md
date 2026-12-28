# DevStation role routes v1

The Bridge keeps the locked Equilíbrio selection and the main / executor / reviewer agent IDs. For a new orchestration Adaptive reads ~/.config/adaptive-ai-orchestrator/routes-v1/active. Missing or `equilibrio` preserves the original default. Otherwise the pointer is the lowercase SHA-256 of a private JSON file named <digest>.json in the same directory. DevStation writes the file only after approval. The local user and configuration directory are trusted.

The document contains version 1, authorized true, an optional local profile ID, and routes keyed by chat, planner, worker1, worker2, worker3, specialist, direct and reviewer. Each route contains only model (provider/model) and thinking (a level advertised by the local Gateway). DevStation owns chat defaults. Adaptive stores only route_revision in the checkpoint in addition to existing fields. Keep prior approved revisions for resume. A missing revision blocks recovery. Portable user profiles omit authorization.

The existing scheduler owns specialist admission, direct takeover and the final review barrier. Each live worker has a distinct lease. Recovered executions reacquire their saved lease. Every routed session checks sessions.patch before agent submission and the terminal receipt before accepting results. Reconciliation without a receipt requires assistant metadata from the same session. Failure stops this route without provider failover. Audit records named model-verified identify the role, model, execution and orchestration. Legacy profiles without route_revision retain their existing behavior.

## Contrato de perfis v1

Execute `python -I -m adaptive_orchestrator.profile_contract` no ambiente instalado.
Uma requisição JSON por stdin, resposta JSON em stdout. Exemplo
`{"version":1,"op":"capabilities"}`. Sucesso retorna version e result.
Entrada inválida retorna invalid_request e código 2. As operações de catálogo abaixo usam armazenamento privado.

- validate recebe profiles (até 65, incluindo o padrão) e verifica ida e volta.
- project recebe profile v1 completo. Um campo ausente nos executores significa
  valores distintos. Preserve o perfil original como base.
- resolve recebe profile e changes, alterações parciais por grupo. Orquestrador
  corresponde ao planejador. Executor agrupa worker1 a worker3. Revisor é independente.
  chat, specialist e direct permanecem intactos. O cliente pode fornecer session
  com model e thinking efetivos e pedir "$session" em cada campo do orquestrador.
  A resolução é explícita por execução. Não há captura automática da sessão,
  autorização de execução, validação de disponibilidade no provedor ou mudança no OpenClaw.

## Catálogo compartilhado

Use list para ler profiles, active e stamp. Envie stamp em cada alteração.
save recebe profile e id opcional. Omitir id cria uma entrada. Para duplicar,
envie a cópia com outro nome. delete exige id. activate exige id e profile
idêntico ao salvo, além de authorized=true para perfis personalizados.
Em caso de conflict, releia antes de editar. O perfil ativo permanece imutável.
Novos projetos leem o ponteiro active. Revisões anteriores permanecem intactas.
