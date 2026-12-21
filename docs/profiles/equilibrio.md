# Perfil Equilíbrio 1.0

Disponível no Adaptive AI Orchestrator 0.5.0 para novas orquestrações de projeto.
O identificador é `equilibrio`. A instalação mantém o padrão anterior.

## Responsabilidades

| Papel | Esforço | Quando atua |
|---|---|---|
| Coordenador no chat do OpenClaw | Médio | Recebe o objetivo e acompanha o projeto |
| Planejador do Adaptive | Baixo | Decompõe o trabalho e propõe dependências |
| Executor | Baixo | Implementa, testa e documenta cada unidade |
| Especialista | Médio | Investiga e tenta resolver uma unidade devolvida |
| Coordenador em execução direta | Médio | Assume a unidade após a falha do especialista ou por decisão expressa |
| Revisor final | Médio | Avalia o resultado em sessão separada após as demais unidades |

O Adaptive solicita `openai/gpt-6.3-astra` e velocidade padrão (`fastMode=false`).
As rotas internas usam exclusivamente Baixo e Médio, sem modelos alternativos.
O chat de origem é controlado pelo OpenClaw. Configure nele GPT-6.3 Astra,
Médio e velocidade padrão. O Adaptive não edita as preferências desse chat.
O planejamento interno usa Baixo mesmo quando a identidade é a do coordenador.

## Ativação

Confirme no catálogo autenticado o identificador exato do modelo. Confirme
também a disponibilidade de duas identidades diferentes do OpenClaw, uma
para o coordenador e outra para execução, com acesso ao mesmo projeto.
O Adaptive requer a variável `ADAPTIVE_OPENAI_OAUTH_PROFILE` com a referência
do perfil OAuth. Não armazene tokens nos perfis ou no repositório.

```bash
openclaw models list --provider openai
openclaw agents list
adaptive-orchestrator agent-roles default
adaptive-orchestrator execution-profile default
adaptive-orchestrator execution-profile show equilibrio
```

Se necessário, configure os papéis seguindo [a política de agentes](../execution-profiles.md).
Verifique se a Bridge passa um executor compatível. Use o comando abaixo
somente quando quiser adotar Equilíbrio em novos projetos.

```bash
adaptive-orchestrator execution-profile set-default equilibrio \
  --authorize --actor user --reason "Adotar Equilíbrio para novos projetos"
```

Para reverter, use o mesmo comando com o identificador anterior e ajuste
a justificativa. O perfil altera o grafo de revisão. Para entrar ou sair dele,
inicie uma nova orquestração. A retomada mantém o perfil do checkpoint.

## Execução e recuperação

- Há três vagas por orquestração, sem vagas extras por lentidão. O agendador
  repõe vagas livres respeitando dependências e conflitos de escrita.
- O especialista ocupa uma vaga e há no máximo um por vez. A recuperação
  automática requer autonomia compatível e recuperação habilitada. Depois de
  esgotadas as estratégias comuns, o mecanismo de transferência registra uma
  substituição para uma tentativa especializada, com o diagnóstico anterior.
- Se essa tentativa se esgotar, o coordenador pode assumir a unidade em
  sessão própria. Ele recebe instruções para executar diretamente e preservar
  o trabalho aceito. A mesma cadeia não cria outro especialista recursivamente.
  O [comando de transferência direta](../execution-profiles.md) continua disponível.
- Falta de cota segue a política de pausa. Não autoriza transferência para
  contornar limites. Uma indisponibilidade de infraestrutura exige diagnóstico.
- A unidade reservada `adaptive-final-review` usa uma sessão própria do agente
  executor. Ela deve examinar evidências sem editar, registrar as conclusões
  e incluir a linha exata `ADAPTIVE_FINAL_REVIEW: APPROVED` somente se aprovar.
  A marca é necessária e a avaliação usual continua valendo. A revisão
  não admite transferência direta. Aprovação humana obrigatória permanece válida.

## Homologação

Primeiro use `--plan-only` em um projeto de teste. Confira a unidade final e
suas dependências. Execute então em ambiente descartável, confira os eventos
`model_selected`, os esforços enviados, os estados de transferência e o parecer
final. Confirme que o Gateway instalado aceita o modelo e a velocidade.
Os testes com Gateway simulado não medem consumo da assinatura.
