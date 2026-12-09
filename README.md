# Nota de Uso do Claude

Widget estilo Notas Autoadesivas do Windows que mostra quanto você já usou dos limites do Claude (sessão de 5 h e semana).

- Barras por limite, com cor pelo uso (verde, amarelo, laranja, vermelho)
- Contagem regressiva do reinício e projeção de quando o limite acaba
- Aviso do Windows e piscada ao passar de 80% e 95%
- Histórico de uso por dia, modo compacto, ícone na bandeja
- Opções no menu para abrir com o Windows e criar ícone na área de trabalho

## Como usar

Requer Windows e Python 3.12+ (só biblioteca padrão). Rode:

    pythonw nota_uso_claude.pyw

Na primeira vez, entre com sua conta do Claude pelo navegador. Os tokens ficam criptografados (DPAPI) em `%APPDATA%\NotaUsoClaude`; os arquivos do Claude Code não são tocados.
