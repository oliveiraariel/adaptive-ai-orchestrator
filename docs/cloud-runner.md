# Adaptive em servidor remoto · fase 9 experimental

O DevStation usa SSH para pedir uma execução ou consultar o estado. O Adaptive, o Gateway, a Bridge, o perfil ativo, as skills, os executores e a cópia Git ficam no servidor. A máquina cliente não precisa de um checkout. O servidor precisa permanecer ligado, com o gerenciador de serviços do usuário ativo após desconexão. O fechamento do PC durante o envio pode deixar a admissão incerta.

## Preparação de um host de teste

1. Use uma conta Linux dedicada em ambiente descartável, isolado de dados pessoais. Requer Python 3.12+, systemd de usuário, Git e uma instalação funcional do perfil OpenClaw do DevStation com Adaptive e Bridge. Confira o Gateway local em 127.0.0.1:18789, o perfil de execução e os modelos no servidor. Para repositórios privados, configure o GitHub CLI no servidor com acesso mínimo de leitura. Use apenas código confiável. A pasta por tarefa não é uma sandbox de segurança.
2. No servidor, na raiz desta revisão do Adaptive, instale o receptor com os comandos abaixo. O arquivo de autorização deve conter um nome exato por linha, por exemplo `dono/projeto`. Edite-o com sua conta. Sem essa autorização o envio é recusado.

```sh
install -Dm700 scripts/cloud_runner.py "$HOME/.local/bin/adaptive-cloud.py"
install -d -m 700 "$HOME/.config/adaptive-cloud"
touch "$HOME/.config/adaptive-cloud/repositories"
chmod 600 "$HOME/.config/adaptive-cloud/repositories"
```

3. Configure o alias SSH **devstation-cloud** no cliente. Confira a chave do host por um canal confiável antes de registrá-la. Use uma identidade dedicada com autenticação em lote. Restrinja a chave no servidor ao comando `python3 -I ~/.local/bin/adaptive-cloud.py`, sem encaminhamentos. Não exponha o Gateway na Internet.
4. Em **Visão geral → OpenClaw → Execução remota**, informe o repositório, o SHA completo e um objetivo autorizado. O objetivo fica gravado no servidor e pode aparecer nos argumentos dos processos. Não inclua segredos. Confirme o uso de modelos somente após conferir o plano da conta remota.

## Operação

O receptor aceita apenas JSON em stdin. Exemplo de envio com valores ilustrativos e consulta subsequente em chamadas separadas.

```json
{"repo":"dono/projeto","sha":"0123456789012345678901234567890123456789","objective":"Revisar os testes de cadastro"}
```

```json
{"job":"0123456789abcdef0123456789abcdef"}
```

Cada combinação exata de entrada reserva um identificador em `~/.local/state/adaptive-cloud/<id>`. Repetir a entrada consulta a mesma reserva, inclusive após falha. A fila usa uma unidade transitória `adaptive-cloud-<id>.service`. Consulte `journalctl --user -u adaptive-cloud-<id>.service` e o Control Room do servidor se o estado não avançar. Não remova uma reserva sem verificar processos ativos e preservar os resultados. Reinício do host não reinicia automaticamente a unidade transitória.

O trabalhador verifica Gateway e catálogo de skills, baixa a revisão em HEAD destacado sob `project/`, cria uma sessão real de main e entrega o objetivo à Bridge em modo multiagente, com até três executores por orquestração. O perfil do servidor decide as rotas. A consulta usa o checkpoint do Adaptive quando disponível. Estados intermediários refletem o último evento conhecido. Uma saída sem evidência de conclusão não confirma sucesso.

O receptor não publica resultados nem executa push automático. Inspecione no servidor o diretório do trabalho, os registros de execução e as alterações antes de integrar. A sessão usada para a admissão remota é independente de conversas locais. Provisionamento automático, faturamento e sincronização de perfis entre máquinas estão fora desta entrega.
