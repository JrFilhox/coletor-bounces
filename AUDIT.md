# Auditoria do projeto

## Contexto
Aplicação desktop (CustomTkinter) para coletar endereços com status bounce em servidores de e-mail remotos via SSH. O script `app.py` gerencia a GUI, cria threads por VPS, envia um script Python temporário para `/tmp/mail_log_invalids.py` e salva resultados em `invalidos.txt`.

## Principais riscos e fragilidades
1. **Armazenamento e trânsito de credenciais em texto claro**
   - Credenciais são inseridas no campo de texto, mantidas na memória e enviadas diretamente em chamadas `paramiko.SSHClient.connect` sem qualquer mecanismo de proteção ou limpeza. Se a máquina for comprometida, as senhas podem ser lidas na memória ou no histórico da GUI.
2. **Execução remota de script persistente em `/tmp`**
   - O script é gravado em `/tmp/mail_log_invalids.py` e permanece no host remoto após a execução. Isso aumenta a superfície de exposição (pode ser reutilizado ou alterado por terceiros) e sinaliza a presença do coletor.
3. **Tratamento silencioso de erros de E/S**
   - Funções `ensure_files` e `atomic_append_line` engolem todas as exceções, o que pode mascarar falhas em disco ou permissões, levando a perda silenciosa de dados ou inconsistência no contador de bounces.
4. **Ausência de validação das entradas de VPS**
   - Não há checagem de formato de IP/host ou limite de linhas; entradas malformadas podem causar exceções em threads, dificultando diagnósticos. Também não há limitação para evitar sobrecarga local ao criar muitas threads.
5. **Confiabilidade do contador global**
   - `TOTAL_BOUNCES` nunca é resetado entre execuções do programa (ou entre sessões de coleta). Ao reiniciar ou parar/iniciar, o contador exibe valores acumulados, o que pode gerar interpretações incorretas.
6. **Persistência de estado em `/tmp/mail_log_invalids.state`**
   - O script remoto persiste o offset de leitura em `/tmp`. Se esse arquivo for removido ou alterado, a coleta pode reiniciar do início ou falhar sem visibilidade; além disso, `/tmp` é compartilhado e não autenticado, permitindo tampering por outros usuários no mesmo host.
7. **Dependência implícita de sudo**
   - Para usuários não root, o comando é prefixado com `sudo -n`, mas não há verificação prévia de permissão. Falhas de sudo retornam mensagens genéricas; não há fallback ou orientação ao usuário.
8. **Falta de logging centralizado ou persistente**
   - O log mostrado na GUI não é gravado em arquivo; em caso de crash ou fechamento, mensagens diagnósticas são perdidas, prejudicando auditoria posterior.

## Oportunidades de mitigação
- Sanitizar inputs de VPS (validar IP/hostname, número máximo de entradas) e apresentar erros claros antes de iniciar threads.
- Evitar persistência de scripts remotos: usar `stdin` do `exec_command` ou remover o arquivo temporário ao final da coleta.
- Tratar exceções de E/S explicitamente e notificar o usuário quando `invalidos.txt` não puder ser escrito.
- Redefinir `TOTAL_BOUNCES` a cada nova coleta ou exibir contagem por sessão, para evitar confusão.
- Registrar eventos críticos em arquivo local com rotação e timestamps; manter logs para auditoria.
- Revisar requisitos de sudo e reportar mensagens específicas quando o comando exigir privilégios.
- Considerar criptografar ou mascarar visualmente senhas após digitação, ou permitir uso de chaves SSH em vez de senha.

## Itens recomendados para revisão futura
- Testes automatizados (unitários e de integração) para `is_valid_email_simple` e parsing das entradas de VPS.
- Inclusão de ferramentas de linting/formatting para garantir consistência de código.
- Documentar claramente os requisitos de ambiente (Python, bibliotecas, permissões) e comportamento esperado do contador e arquivos temporários.
