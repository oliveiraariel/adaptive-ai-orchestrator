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
{"repo":"dono/projeto","sha":"0123456789012345678901234567890123456789","objective":"Revisar os testes de cadastro","billing":"subscription"}
```

```json
{"job":"0123456789abcdef0123456789abcdef"}
```

Cada combinação exata de entrada, incluindo o modo de cobrança, reserva um identificador em `~/.local/state/adaptive-cloud/<id>`. Repetir a entrada consulta a mesma reserva. A exceção é um reenvio explícito após recusa de assinatura, antes de iniciar o projeto. A fila usa uma unidade transitória `adaptive-cloud-<id>.service`. Consulte `journalctl --user -u adaptive-cloud-<id>.service` e o Control Room do servidor se o estado não avançar. Não remova uma reserva sem verificar processos ativos e preservar os resultados. Reinício do host não reinicia automaticamente a unidade transitória.

O trabalhador verifica Gateway e catálogo de skills, baixa a revisão em HEAD destacado sob `project/`, cria uma sessão real de main e entrega o objetivo à Bridge em modo multiagente, com até três executores por orquestração. O perfil do servidor decide as rotas. A consulta usa o checkpoint do Adaptive quando disponível. Estados intermediários refletem o último evento conhecido. Uma saída sem evidência de conclusão não confirma sucesso.

O receptor não publica resultados nem executa push automático. Inspecione no servidor o diretório do trabalho, os registros de execução e as alterações antes de integrar. A sessão usada para a admissão remota é independente de conversas locais. Provisionamento automático, faturamento e sincronização de perfis entre máquinas estão fora desta entrega.

## Fase 10 · Admissão por assinatura

Atualize o receptor e o cliente juntos. A consulta anterior por identificador continua disponível. Cada envio novo exige o campo billing. O valor padrão do DevStation é `subscription`. A exceção `metered` permite rotas cobradas e exige autorização no cliente para cada envio. O receptor confia no titular da chave SSH para essa escolha. Mudar o modo cria outra reserva.

A consulta `{"check":"subscription"}` inspeciona o perfil Equilíbrio, as rotas ativas e as fontes de autenticação do Orquestrador, Executor e Revisor. Ela usa models status e models.authStatus, sem --probe, checkout ou inferência. Retorna apenas chatgpt, claude, plans ou unverified. Em caso de recusa, verifique no servidor as contas dos três agentes, a existência de chaves de API no ambiente e os modelos alternativos.

- OpenAI exige uma conta OAuth válida e um plano reconhecido. O acesso via chave de API não comprova assinatura.
- Claude exige a rota explícita claude-cli e autenticação nativa indicada como assinatura. Uma rota anthropic genérica pode usar API e fica de fora.
- A conferência inclui os modelos padrão dos agentes. Um perfil misto pode exigir mais de uma conta. Rotas ausentes, fontes ambíguas e modelos alternativos impedem a admissão no modo por assinatura.

O trabalhador repete a verificação antes de baixar a revisão. Após corrigir uma recusa, envie novamente os mesmos dados. Consultar o estado não envia outra tarefa. A verificação é pontual. Ela não mede saldo, não bloqueia compras de créditos no provedor e não garante que o plano cobrirá toda solicitação. Evite alterar o perfil ou as contas durante uma execução. Não habilite créditos extras se quiser se limitar à franquia.

## Fase 11 · Preparação da VPS

Para usar o painel gráfico, instale o receptor desta fase conforme a preparação descrita acima. O alias anterior continua opcional. A nova consulta de diagnóstico usa `{"check":"vps"}` e devolve a versão 11 do protocolo e cinco indicadores booleanos. Exige Git, systemd-run, OpenClaw, Python do Adaptive, Bridge, uma lista de repositórios com pelo menos uma entrada válida, acesso ao gerenciador systemd do usuário, permanência da sessão (linger) e a autenticação da Bridge com as skills disponíveis.

No console confiável do provedor leia `cat /etc/ssh/ssh_host_ed25519_key.pub`. Copie a linha pública para o DevStation. A chave do usuário é separada e deve estar autorizada para a conta Linux dedicada. Confirme em `loginctl show-user "$USER" -p Linger` se aparece yes. Se a política do servidor permitir, o administrador pode habilitar a permanência com `loginctl enable-linger NOME_DO_USUARIO`. O painel não executa essa alteração.

O diagnóstico não testa cobrança, acesso individual a cada repositório ou recuperação após reiniciar a VPS. A desativação no cliente não encerra processos nem revoga chaves do servidor.
