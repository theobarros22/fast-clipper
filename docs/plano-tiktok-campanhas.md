# Plano de implementação TikTok no Fast Clipper

O piloto permite a um operador vincular uma conta TikTok, enviar um vídeo público para uma campanha, contar as visualizações observadas a partir do aceite e fechar a campanha manualmente com um demonstrativo reproduzível. O Studio continua rodando na máquina da equipe com FastAPI, SQLite e a interface web local.

**Base verificada.** Branch `main`, commit `022b267`. A aba Resultados e Exportação e as rotas `/api/v1/studio/results` já registram resultados manuais. Esses registros continuam independentes do histórico de contagem das campanhas. O cofre de OAuth existente é um protótipo que usa Base64 com hash, sem criptografia reversível segura para guardar credenciais. [Studio](../fastclipper/web/studio.html#L965) · [Rotas de resultados](../fastclipper/api/app.py#L1965) · [Cofre atual](../fastclipper/social/oauth_vault.py#L70) · [Plano vigente](plano-mestre-v3.md#L4)

## Decisões propostas para o piloto

- Uma máquina Windows controlada pelo mantenedor, uma conta TikTok ativa e uma campanha aberta por vez. Publicação pelo próprio criador no TikTok. Fechamento e pagamento são ações distintas. O fechamento gera o valor aprovado e um CSV, e o pagamento ocorre fora do Fast Clipper.
- Taxa fixa em BRL por 100 mil views, sem mínimo obrigatório nesta primeira versão. A taxa e a moeda ficam fixas ao abrir a campanha. Some as views dos clipes aprovados e arredonde o resultado do titular uma única vez para centavos. Guarde taxa e valores monetários em centavos inteiros.
- Use a primeira leitura bem-sucedida no aceite como base. A contagem representa a diferença entre dois totais observados na API. A API não fornece o horário de cada view, então o intervalo de atualização do TikTok limita a precisão da atribuição.
- Um mesmo `video_id` pode ser inscrito uma vez por campanha. A janela do piloto aceita só vídeos publicados a partir da abertura da campanha. O identificador do vídeo é texto para preservar todos os dígitos no JavaScript e no SQLite.

## 0. Preparar o sandbox e a base local

- [ ] Registrar o piloto no TikTok Developer Portal com Login Kit para desktop e Display API. Solicitar `user.info.basic` e `video.list`, cadastrar a URI de retorno local e incluir uma conta de teste. Descrever no pedido o uso de `view_count` para apuração e a retenção prevista. Confirmar que a aprovação cobre esse uso antes de apurar pagamentos reais. [Login Kit Desktop](https://developers.tiktok.com/docs/en/login-kit-desktop) · [Revisão de apps](https://developers.tiktok.com/docs/en/app-review-guidelines)
- [ ] Criar uma tarefa e uma branch próprias, conforme as regras do checkout. Fazer backup do SQLite antes de testar a migração. Usar a `.venv` existente para as verificações.
- [ ] Habilitar o recurso apenas com configuração explícita do piloto, em `127.0.0.1`. O segredo do app é provisionado pelo mantenedor na instalação de teste, armazenado no cofre do Windows e lido pelo processo Python local. Antes de distribuir o recurso, mover a troca e renovação de tokens para um serviço controlado pelo mantenedor e revisar a licença da edição pública. [Gestão de tokens](https://developers.tiktok.com/docs/en/oauth-user-access-token-management) · [Licença do checkout](../LICENSE.md)

**Aceite.** Aplicativo de teste e conta autorizada disponíveis, base existente abre após a migração e o recurso vem desativado por padrão.

## 1. Vincular a conta TikTok

- [ ] Criar um cliente em `fastclipper/social/tiktok_client.py` para autorização, troca, renovação, revogação, perfil e consulta de vídeos. Abrir a autorização no navegador com `state` aleatório, de uso único e com validade curta, e PKCE `S256`. Vincular o retorno à sessão local que iniciou a operação. A URI da troca deve ser a mesma da autorização.
- [ ] Validar os escopos realmente concedidos. Guardar `open_id`, nome exibido, escopos, vencimentos e referência ao cofre no SQLite. Guardar tokens no Windows Credential Manager ou sob DPAPI, associados ao usuário local. Serializar a renovação por conta e salvar o `refresh_token` novo antes de reutilizar a sessão. Na desconexão, parar a coleta e tratar a revogação com a API. [Troca de código](https://developers.tiktok.com/docs/en/oauth-get-a-user-access-token) · [Renovação](https://developers.tiktok.com/docs/en/oauth-refresh-a-user-access-token)
- [ ] Montar um `APIRouter` de campanhas no FastAPI. As ações do operador devem exigir sessão local validada pelo servidor e proteção contra requisições de outra origem. O `get_auth_context` existente aceita cabeçalhos fornecidos pelo cliente e usa um papel padrão de administrador. Criar autorização própria para as rotas de campanhas. [Função atual](../fastclipper/api/app.py#L569)

**Aceite.** Conectar, reiniciar o Studio, reconectar após revogação e rejeitar retorno com `state` errado, repetido ou escopo incompleto. Verificar ausência de segredos em respostas, logs e SQLite.

## 2. Validar o link e registrar o aceite

- [ ] Adicionar na aba de resultados a área Campanhas, com seleção da campanha, campo de link e ação **Validar link**. Aceitar inicialmente a URL completa `https://www.tiktok.com/@perfil/video/<id>` e descartar parâmetros de compartilhamento. Para URLs curtas, pedir o link completo no piloto.
- [ ] Prévia `POST /api/v1/campaigns/{id}/clips/preview`. Extrair o ID e chamar `POST /v2/video/query/` com o token da conta autorizada e os campos `id`, `create_time`, `share_url`, `video_description` e `view_count`. Exigir retorno do ID exato, data elegível, campanha aberta e evento ainda não inscrito. Quando o ID não vier, informar que o vídeo não pôde ser confirmado nessa conta. O retorno vazio, por si só, não identifica se o vídeo é de outro perfil, privado ou indisponível. [TikTok Query Videos](https://developers.tiktok.com/docs/en/tiktok-api-v2-video-query)
- [ ] Confirmação `POST /api/v1/campaigns/{id}/clips`. Fazer uma leitura nova. Na mesma transação SQLite, confirmar que a campanha segue aberta e registrar o clipe, a base, os horários de coleta e aceite e a próxima coleta. Tratar reenvio idempotente com `UNIQUE(campaign_id, video_id)`. Sem `view_count` válido, a submissão fica sem aceite para nova tentativa.

**Aceite.** Um vídeo válido entra uma vez. Um vídeo de outra conta, um anterior à abertura e um vídeo com métrica ausente ficam fora. Dois envios concorrentes criam um registro com uma única base.

## 3. Coletar e exibir as visualizações

- [ ] Usar um coletor no processo do Studio e `next_poll_at` persistido no SQLite. Começar com uma coleta a cada 30 minutos, como configuração interna, e lotes de até 20 IDs **por conta**. Na abertura do Studio, retomar itens vencidos. Exibir quando o Studio ficou offline e quando a última leitura aconteceu. [Limites da API](https://developers.tiktok.com/docs/en/tiktok-api-v2-rate-limit/)
- [ ] Registrar as leituras de forma incremental com `clip_id`, total observado, `fetched_at` e identificador do lote. O painel mostra `último total observado − base` para clipes sem pendência. Em `429` e falhas transitórias, manter a última leitura, adiar a tentativa e mostrar o dado como desatualizado. Conta revogada exige reconexão. Vídeo indisponível ou contador que caiu entra em revisão, com o motivo e os valores registrados. Ausência de leitura nunca vira zero.
- [ ] Separar os valores de campanha dos campos manuais de 24 h e 7 d. Associar o clipe a um resultado local existente apenas se houver vínculo explícito pelo operador.

**Aceite.** Base `8.000` e nova leitura `20.000` exibem `12.000` acumuladas. Reiniciar o Studio preserva a base. Falha, contador em queda e ausência da métrica geram estados distintos de uma leitura válida.

## 4. Fechar a campanha manualmente

- [ ] O operador aciona **Preparar fechamento**. A campanha passa de `aberta` para `em fechamento`, para novos aceites e suspende a coleta de rotina. A preparação busca leituras finais e mostra a hora de cada coleta. O corte do piloto é a leitura final por clipe dentro da mesma rodada, não um fechamento retroativo em um segundo exato.
- [ ] Exibir clipes aptos, excluídos e pendentes. Antes de confirmar, resolver qualquer pendência por nova coleta ou excluir o clipe com motivo. Se a primeira leitura final tiver mais de 15 minutos, refazer a rodada e gerar nova prévia. Mostrar taxa, quantidade aprovada e valor em BRL. O operador também pode cancelar a preparação e voltar a aceitar clipes.
- [ ] Na confirmação, validar a versão da prévia e gravar, numa só transação, um único fechamento com os IDs das leituras finais, valores, hora do operador e motivos de exclusão. Transicionar para `fechada` e bloquear novos aceites. Repetir a confirmação retorna o mesmo fechamento. Após fechar, o CSV é gerado a partir do registro fixado, inclusive após reiniciar o Studio.

**Aceite.** A campanha com 12 mil views aprovadas a R$ 80 por 100 mil fecha em **R$ 9,60**. Duplo clique não duplica fechamento. Uma atualização tardia não altera o demonstrativo. Um clipe pendente exige nova coleta ou exclusão explícita.

## Arquivos e verificações

| Área | Ponto de implementação |
| --- | --- |
| Integração e credenciais | `fastclipper/social/tiktok_client.py` e módulo pequeno de credenciais Windows em `fastclipper/social/`. |
| Regras e rotas | Novo pacote `fastclipper/campaigns/` com módulo de serviço e rotas. Registrar o router e o ciclo de vida do coletor em `fastclipper/api/app.py`. |
| Persistência | Seguir o padrão de `fastclipper/storage/sqlite_store.py`. Tabelas aditivas para conta social, campanha, clipe, leituras e fechamento. |
| Operação no Studio | `fastclipper/web/studio.html`, dentro de Resultados e Exportação. |
| Verificação | `tests/test_tiktok_campaigns.py` com respostas simuladas, SQLite temporário e relógio controlado. Cobrir aceite concorrente, recuperação após reinício, rotação de token, queda da métrica e fechamento idempotente. |

Executar os testes focados e a suíte do checkout, na raiz do repositório, antes do piloto. Em seguida, reproduzir no sandbox o fluxo completo com um vídeo público de uma conta autorizada, duas leituras separadas e um fechamento de teste. O ensaio precisa mostrar de onde veio cada número do CSV e confirmar o que o sandbox permite observar sobre o atraso da métrica.

```powershell
& .\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests\test_tiktok_campaigns.py
& .\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
```
