# Engenharia de um sistema desde a primeira conversa

O perfil opcional full-system/v1 usa o catálogo do [Ariel Agent Skills](https://github.com/oliveiraariel/ariel-agent-skills/tree/main/documentation-governance/references). A equipe define o produto. O Adaptive restringe as tarefas declaradas ao recorte aprovado. Mantenha a cópia do manifesto junto ao produto no Git.

## Início no OpenClaw

> Quero começar um sistema do zero. Use engineering-lifecycle e documentation-governance. Descubra o público, o problema e um exemplo de sucesso. Apresente a visão preliminar, restrições e dúvidas. Não escolha a tecnologia nem implemente ainda. Aguarde a decisão do responsável para registrar a visão e habilitar o perfil.

Em uma instalação existente do bootstrap, termine as execuções ativas e confira se os dois repositórios estão limpos em main. Use `adaptive-openclaw-update --skip-openclaw --skip-e2e` para atualizar o par, sem trocar a versão do OpenClaw nem disparar o piloto com modelo real. Confira o resultado do verificador e a disponibilidade das skills no agente escolhido. Abra uma sessão nova. O launcher instalado resolve o catálogo automaticamente com `adaptive-engineering init` na pasta do novo produto.

Para uma instalação manual, instale a revisão do Adaptive com o novo comando no ambiente Python usado pelo operador. A partir da raiz do produto, use uma cópia confiável das skills. Os repositórios abaixo são irmãos apenas neste exemplo.

```sh
adaptive-engineering init --profile ../ariel-agent-skills/documentation-governance/references/full-system-v1.json
adaptive-engineering status
```

Use a mesma raiz em adaptive-orchestrator orchestrate --project-root. O comando de inicialização reserva .engineering e recusa sobrescrever uma pasta existente. Não há mudança automática de projetos legados. Uma pasta reservada sem manifesto válido interrompe o planejamento. O perfil v1 destina-se a um projeto novo com a estrutura abaixo. Confira a compatibilidade antes de adotá-lo.

## Entrevista e continuidade

Na raiz do produto, execute `adaptive-engineering interview`. A primeira pergunta de visão é Q-V-1. Consulte [o roteiro da entrevista](https://github.com/oliveiraariel/ariel-agent-skills/blob/main/documentation-governance/references/phase-interview.md). Use grilling e grill-me para investigar lacunas, grill-with-docs para registrar decisões autorizadas. Exemplo fictício de uma resposta e uma pergunta adicional que depende dela.

```sh
adaptive-engineering answer --id Q-V-1 --state answered --by "Revisor" --text "Reduzir o tempo de cadastro dos atendentes de dez para três minutos."
adaptive-engineering ask --id Q-V-4 --doc DOC-01 --after Q-V-1 --text "Quem mede o tempo e em que amostra?"
adaptive-engineering interview
```

Confira available, waiting e blocked. Registre propostas como proposed e impasses como blocked. Só answered e na com justificativa liberam dependências. Alterar uma resposta invalida as respostas dependentes e preserva o histórico. Registre a fonte e o motivo, sem segredos. As respostas ficam no manifesto. O evento de início leva apenas fase e contadores da entrevista, que representam aquele instante. Para dados atuais consulte a CLI. Projetos antigos sem interview_version mantêm o fluxo anterior.

## Operação pelo responsável

Cada execução deve ter um objetivo limitado à fase atual. Guarde em docs/engineering/ID.md as decisões, fontes vigentes, justificativas de dispensa e referências às evidências. O ID é V, P ou 02 até 14. O responsável deve encerrar o trabalho ativo, conferir o conteúdo e só então executar o aceite. Exemplo para a visão já revisada em docs/engineering/V.md:

```sh
adaptive-engineering approve --phase V --by "Responsável pelo produto"
adaptive-engineering status
```

Use o nome real do revisor. O comando registra autor declarado, horário UTC e hashes SHA-256. Cada aprovação move uma fase. Revise as alterações no Git e preserve as evidências. Uma fase concluída exige nova execução para o objetivo seguinte. Para retomar a mesma execução, preserve o manifesto e os arquivos aprovados. Se mudar uma regra, pare os workers, versione o histórico e reabra a primeira fase impactada, por exemplo:

```sh
adaptive-engineering reopen --phase 03 --by "Responsável pelo produto"
```

O histórico conserva os aceites substituídos. A v1 reabre também todas as fases posteriores, de forma conservadora. Revise alterações locais feitas por workers antes de uma mudança e inicie outra execução. O perfil não desfaz gravações já realizadas.

## Contrato de escrita

O plano v1 continua compatível. O vínculo com a fase fica no checkpoint. A CLI project-status expõe engineering com fase, revisão, critérios por unidade e bloqueios. O agendador verifica cada unidade pronta, inclusive após replanejamento, e antes do aceite do resultado. Uma ação independente de leitura pode prosseguir quando outra tarefa for bloqueada.

| Fase | Além da ata da fase atual | Evidência necessária |
|---|---|---|
| V a 09 | Apenas docs/engineering/trace.json na 03 | Em P mencionar individualmente DOC-01 a DOC-20. Em 03 cadastrar um registro por critério ativo. |
| 10 | src/, tests/, migrations/ | Backend vinculado a critério |
| 11 | src/, tests/, web/ | Interface e integração |
| 12 | tests/, docs/engineering/tests/ e docs/engineering/results.json | Todos os critérios com PASS, arquivos de evidência e uma única versão |
| 13 | dist/ e releases/ | releases/delivery-manifest.json no formato de domain/release_delivery.py com pacote, versão testada, hash e relatório locais |
| 14 | docs/operations/ | Ata revisada com recuperação, suporte e responsável |

A partir da 10 inclua em inputs de cada unidade que grava pelo menos um ID ativo exato. Declare filesystem.write e caminhos literais relativos a arquivos. A autorização do runtime continua necessária. A publicação externa fica fora do perfil. O encerramento DONE aceita somente leitura.

Exemplo de trace.json para um fluxo de cadastro:

```json
[{"criterion":"CA-01","rule":"RN-01","requirement":"RF-01","scenario":"UC-01","expected":"Recusar duplicidade sem criação extra"}]
```

Exemplo de results.json com referência a um relatório produzido pelo teste:

```json
[{"criterion":"CA-01","component":"src/accounts.py","test":"test_duplicate","result":"PASS","version":"1.0.0","evidence":"docs/engineering/tests/run.txt"}]
```

## Limites e piloto

O controle é operacional. Ele valida os campos declarados e a integridade dos arquivos vinculados. O nome em --by é uma declaração, sem assinatura de identidade. O responsável deve revisar o conteúdo, a pertinência de cada vínculo, o código que produziu o pacote e a autenticidade dos testes. Proteja o manifesto e a branch com revisão humana. O agendador não atua como sandbox do sistema operacional. O modo avulso de uma tarefa e execuções fora do agendador contínuo não passam por este controle.

Para reproduzir os testes com a cópia real do perfil, na raiz do Adaptive:

```sh
TEST_FULL_SYSTEM_PROFILE="$PWD/../ariel-agent-skills/documentation-governance/references/full-system-v1.json" python -m pytest tests/application/test_engineering.py -q
```

A suíte usa um runtime simulado e um ZIP temporário. Para homologar no ambiente instalado, rode uma descoberta sem código, tente uma gravação antecipada e confira o bloqueio em project-status. Depois acompanhe uma fatia com critério, teste, retomada e entrega. Confira os arquivos locais, as sessões reais e o pacote. Nenhuma validação automatizada substitui esse piloto instalado.

Para portfólio, automação Git, pesos e recuperação consulte [Projetos](PROJECTS.md).
