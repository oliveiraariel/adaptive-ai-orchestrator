# Projetos, automação e recuperação

## Instalação local

Use Linux, Python 3.12+, Git com autenticação não interativa de usuário e o catálogo atualizado. Termine os trabalhos ativos, confira as cópias limpas e atualize o par Adaptive e Ariel Agent Skills. O verificador completo com modelos reais é uma operação separada e consome cota.

```bash
adaptive-openclaw-update --skip-openclaw --skip-e2e
adaptive-project-service
```

O segundo comando instala e habilita um timer de usuário. Executa uma vez por minuto após o término da leitura anterior, sem turno de IA. Requer sessão systemd do usuário. Para suspender use `adaptive-project-service --stop`. O serviço independente não exige o painel aberto. O sistema desligado não faz novos envios. Para uma instalação sem systemd agende `adaptive-project tick` no mesmo ambiente. Use o mesmo XDG_STATE_HOME para o painel e o serviço.

Atualize o repositório privado do Control Room separadamente. Na cópia de trabalho limpa da main, valide o remoto, preserve eventuais unidades personalizadas, use a versão desejada do Node, execute `git pull --ff-only origin main`, `node --test`, `bash scripts/install-openclaw-workspace.sh` e `openclaw-workspace restart`. Confira Operações e Projetos em http://127.0.0.1:8787/projects.

## Um projeto por raiz

Execute na raiz exclusiva do produto. Inicialize somente uma vez. Um repositório Git já existente dispensa git init.

```bash
git init -b main
adaptive-engineering init
adaptive-project register
adaptive-engineering interview
adaptive-project show
```

O registro local mostra o progresso sem autorizar envio. Para um manifesto full-system/v1 anterior sem plano, revise e versione o estado antes de usar `adaptive-engineering migrate --by "Responsável"`. O comando importa o plano do catálogo instalado e preserva aprovações. Não injeta entrevistas retroativas. Execute register depois. Use `adaptive-project --root "/outra/pasta" register --move` para transferir o mesmo ID. Uma mudança de pasta desliga a sincronização até nova configuração. `remove` descadastra sem apagar arquivos ou checkpoints.

## Critérios e atividades

Consulte o [fluxo de engenharia](FULL-SYSTEM-V1.md). A fonte é .engineering/manifest.json com projeto, plano, revisões e histórico na mesma substituição atômica. O hash encadeado detecta alterações acidentais. Não é assinatura de identidade. A proteção depende de permissões e da revisão humana. O nome é inicialmente o da pasta. O ID sobrevive a clones. O resumo da entrevista no painel contém só IDs, documentos e estados.

O catálogo começa com 100 pontos. Cada fase divide seus pontos entre as atividades aplicáveis conforme seus pesos relativos. Dispensa justificada remove o peso interno da atividade. A última atividade é reservada ao aceite da fase. Reabertura retira o crédito correspondente. Ajustar pontos ou acrescentar tarefa registra outra revisão e conserva a curva anterior. O escopo de fases aprovadas exige reabertura.

```bash
adaptive-engineering scope --phase 10 --points 25 --id 10-extra --share 10 --title "Conciliação" --by "Responsável"
adaptive-engineering activity --id V-1 --state review --by "Responsável" --reason "Ata para revisão"
adaptive-engineering activity --id V-1 --state accepted --by "Responsável" --reason "Exemplo conferido" --evidence docs/engineering/V.md
```

Estados permitidos são planned, active, waiting, review, blocked, accepted, reopened e na. Para o aceite das fases 10 a 12 por atividade, inclua --criterion com ID da matriz aprovada. Prefira evidências estáveis por atividade. Alterar uma evidência já aceita exige reabrir a atividade com --state reopened ou a fase aprovada com reopen. Uma alteração na entrevista invalida os aceites parciais da fase. A aprovação da fase aceita em conjunto as tarefas ainda não avaliadas e exige que toda decisão individual esteja aceita ou dispensada. O responsável confere a ata e a evidência antes do aceite. Termine a execução antes de modificar decisões. Cada revisão pede uma nova execução. Vincule IDs de atividades e critérios nos inputs das unidades. Heartbeat e término de execução nunca dão pontos.

## Sincronização opcional por projeto

Confira os arquivos e a autorização para publicar o histórico. O manifesto contém perguntas e respostas. Nunca registre segredos, dados pessoais desnecessários ou credenciais nele. O serviço usa uma cópia Git isolada, sem alterar HEAD, índice ou branches do checkout. A branch work/ID contém snapshots do escopo autorizado com histórico independente, sem mesclar na main. Para integrar uma versão oficial, use uma branch de revisão baseada na main com as alterações selecionadas. Não faça merge automático entre históricos independentes.

Comece localmente. Crie antes uma pasta de backup em outro dispositivo protegido e montado. Substitua o caminho do exemplo. Omitir --backup desativa essa cópia.

```bash
adaptive-project enable --include docs --include src --include tests --include web --include migrations --backup "/mnt/backup/projeto"
adaptive-project checkpoint
```

Para habilitar envio privado, confira o URL, a visibilidade, os workflows disparados por push e as permissões do usuário de serviço. Restrinja a credencial ao repositório escolhido. Nunca informe tokens na linha de comando. --private-confirmed registra sua confirmação e não consulta as permissões do GitHub. O envio inclui checkpoints locais anteriores. Repita todas as opções em cada enable.

```bash
adaptive-project enable --include docs --include src --include tests --include web --include migrations --backup "/mnt/backup/projeto" --remote git@github.com:CONTA/PROJETO.git --private-confirmed
```

Só entram o manifesto e arquivos rastreados ou não ignorados dos caminhos explícitos. Adicione arquivos de raiz como README.md e configurações revisadas com --include. Revise arquivos já rastreados mesmo quando ignorados. O filtro conservador bloqueia nomes suspeitos, alguns padrões de segredo, links simbólicos, arquivos ocultos, binários e arquivos acima de 8 MB. Não detecta todo segredo ou dado pessoal. ZIP exige --include do caminho e --allow-zip com SHA-256 exato do conteúdo previamente inspecionado. Inclua relatório e manifesto de entrega. Evidência aprovada ausente impede novo envio. Artefatos fora do escopo exigem cópia separada.

O serviço agrupa alterações comuns depois de 5 minutos estáveis ou de 15 minutos pendentes na primeira oportunidade consistente. Uma nova revisão de engenharia antecipa a tentativa. Unidades ativas registradas e checkpoints ilegíveis suspendem a captura. Mudanças concorrentes detectadas adiam a tentativa. Interrompa editores e workers antes do fechamento diário para garantir consistência. A branch local funciona como fila durável. Falha de rede mantém o commit local. O serviço compara o hash publicado com a referência remota. Divergência interrompe a publicação, sem force push. Confira origem e logs antes de corrigir. Arquivos removidos exigem `adaptive-project checkpoint --confirm-deletions` após conferir todas as remoções. Para desligar os envios use `adaptive-project disable`.

## Rotina e restauração

Ao encerrar o dia, peça ao operador para executar `adaptive-project checkpoint` ou aguarde o timer. Confira a aba Sincronização. Um checkpoint local não comprova envio. Uma confirmação só cobre o escopo cadastrado na hora da consulta. Confira também a data da cópia independente. Um erro de backup não cancela a tentativa de publicar no remoto. Bundles completos são conservados por commit. Planeje retenção e espaço no volume externo.

O diretório de estado padrão é ~/.local/state/adaptive-ai-orchestrator/projects. registry.json guarda a configuração local. Os arquivos .state guardam a última projeção e referência confirmada, views.sqlite é reconstruível e portfolio.json abastece o painel. Preserve os repositórios .git locais e o registro em qualquer migração com envios pendentes. Em falha rode `journalctl --user -u adaptive-project.service -n 60 --no-pager`. Corrija a causa e rode `adaptive-project tick`. A última leitura confiável permanece marcada se o manifesto divergir. Não apague o histórico para resolver conflitos.

Para restaurar em outra máquina, pare o timer antigo, confirme o último hash e clone em uma pasta nova. Troque ID e caminhos pelos valores reais.

```bash
git clone --branch work/ID /mnt/backup/projeto/ID-HASH.bundle restaurado
cd restaurado
git fsck --full
adaptive-engineering status
adaptive-project register
adaptive-project show
```

Também é possível clonar diretamente a branch remota. Verifique os pontos, a identidade, os arquivos incluídos, dependências e a última versão. Para adotar a branch existente em uma instalação nova, acrescente --adopt HASH ao enable com o commit remoto completo já verificado. O manifesto remoto deve ser idêntico. Uma cópia mais antiga exige reconciliação manual. Reconfigure credenciais e backup. Somente então habilite o timer na nova máquina. Mantenha um único produtor por projeto, acesso privado ao painel e cópia independente. Esta migração cobre os projetos. Configurações, sessões do OpenClaw e credenciais exigem plano separado.
