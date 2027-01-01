# FlingerinoTracker

Aplicativo desktop em Python/PyQt5 para contabilizar horas de jogos e executáveis no Windows, com histórico de sessões, calendário visual e Discord Rich Presence integrado.

## Funcionalidades

- **Rastreamento em tempo real (1s)** com escrita em disco em buffer (15s) para reduzir desgaste do SSD.
- **Proteção contra perda de dados** (escrita atômica com `fsync`, `.bak` automático e backups diários rotativos em `data\backups`, restaurados sozinhos se um arquivo corromper).
- **Adicionar, remover e vincular `.exe`** diretamente pela interface.
- **Aba Detecção**:
  - **Steam**: ligue "Detectar jogos da Steam" e cada jogo aberto aparece sozinho. Programas da Steam, como o Blender, vão direto para os ignorados.
  - **Ignorados**: itens escondidos da lista e do Calendário, mas com as horas e as sessões ainda contadas. Podem voltar quando quiser.
  - **Emuladores**: adicione o emulador uma vez e cada jogo aberto nele ganha as próprias horas, lidas do título da janela ou do arquivo do jogo. Jogos não identificados ficam separados e podem ser renomeados ou juntados em **Opções**. Os discos de um mesmo jogo contam juntos.
- **Nomes iguais**: cada item tem as próprias horas, mesmo com o mesmo nome. Em **Opções > Nova contagem com o mesmo nome**, o jogo ganha outro item com uma etiqueta (ex.: "2ª vez"), e você escolhe em qual deles as partidas contam.
- **Segundo plano na bandeja do Windows** (perto do relógio) e opção **Iniciar com o Windows**.
- **Instância única** (impede duas cópias contando horas em dobro).
- **Calendário de atividade** com mapa de cores por horas jogadas no dia e linha do tempo de 24h.
- **Histórico de sessões por jogo** (clique em um jogo para ver suas sessões e pule direto para o dia no Calendário).
- **Recuperar do Log** (lê `tracker_debug.log` em streaming para restaurar jogos e sessões; o log guarda um registro a cada 5 min de jogo e ao fechar).
- **Discord Rich Presence** pronto para uso (checkbox para ligar/desligar no rodapé e na bandeja).
- **Verificação automática de atualizações** no GitHub Releases (opcional e silenciosa se estiver offline).

## Onde ficam os dados

Jogos, sessões, ícones e log ficam em `%LOCALAPPDATA%\FlingerinoTracker` (botão **Abrir pasta de dados**), e nada é gravado na pasta do programa. Qualquer cópia do programa usa os mesmos dados.

Até a versão 1.1.0 eles ficavam ao lado do `.exe`. Para atualizar, coloque o `.exe` novo na pasta do antigo e abra-o: os dados são copiados automaticamente, e os originais não são alterados. Se já houver dados em `%LOCALAPPDATA%`, os dois históricos são unidos sem contar a mesma sessão duas vezes.

## Como rodar pelo código-fonte

```powershell
pip install -r requirements.txt
python src/main.py
```

## Como testar

```powershell
python -m unittest discover tests
python verify_tracker.py
```

## Como gerar o `.exe`

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean GameTimeTracker.spec
```

O executável será gerado em `dist/FlingerinoTracker.exe`.
