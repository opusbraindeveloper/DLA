# DLA · DownLoadAnything

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Português](README.pt.md)

O DLA é um aplicativo de código aberto para baixar **vídeos públicos individuais do YouTube** no **Ubuntu 24.04 de 64 bits**. Cole um link, confira o título e a miniatura, escolha a qualidade e a pasta. Os vídeos concluídos ficam na biblioteca local.

**[Baixar o pacote para Ubuntu](https://github.com/opusbraindeveloper/DLA/releases/latest)** · [Código desta versão](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4) · [Capturas em inglês e espanhol](docs/capturas/README.md)

[Visão original e como continuar o DLA](docs/vision.pt.md) · [Compilar e continuar o DLA (EN / ES)](docs/continuity.md)

![Tela de revisão do DLA, com a interface em inglês](docs/capturas/review-en.png)

## Instalação e uso

Salve o pacote Debian e o arquivo `SHA256SUMS` na mesma pasta. Abra um terminal nessa pasta.

```sh
sha256sum -c SHA256SUMS
sudo apt install ./downloadanything_0.3.0-dev16+youtube4_amd64.deb
```

1. Abra **DownLoadAnything** no menu de aplicativos.
2. Cole um link público do YouTube e clique em **Review**. Escolha a qualidade e a pasta.
3. Clique em **Download**. A seção **Library** mostra os vídeos concluídos e permite abrir as pastas.

A interface está disponível em inglês e espanhol. O DLA aceita links normais, curtos e de Shorts. Playlists, transmissões ao vivo, vídeos privados ou protegidos, galerias, lotes e outros provedores estão fora do escopo. O DLA prioriza H.264 e AAC quando essa combinação está disponível.

A biblioteca e as preferências ficam no computador. Ao relatar um problema, omita dados pessoais, caminhos locais e credenciais. [Relatar um problema](https://github.com/opusbraindeveloper/DLA/issues)

Desenvolvido por **Opus Brain Developer**. [Licença MIT](LICENSE)
