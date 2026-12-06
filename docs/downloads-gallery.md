# Downloads Gallery: Museum of AI Slop exhibits

## Open and use it

Open [Downloads Gallery](http://192.168.7.226:8060/) on your local network from the Dragonsuite Dashboard. There is nothing to install or double-click.

1. Open an image. Choose **Keep for exhibit** in the lightbox. Choose **Kept for exhibit** again to remove it from the saved picks. This is separate from Favorites and works across gallery folders in the same browser. Video and unsupported image formats have no Keep button.
2. Open **Exhibit builder** in the gallery header. Choose **Load ZIPs or folders → Load Downloads Gallery picks**. Saved Gallery picks are added to your existing exhibit tray. You can also load DragonArt archives, folders and plain image ZIPs there.
3. Review or reorder the tray, add an exhibit title, and download either a private **preview HTML** or the **exhibit ZIP** containing index.html and only the selected images. Export before closing the builder: the builder tray is temporary. **Clear saved Gallery picks** removes the browser's persistent Gallery list, separately from **Clear picks** in the current tray.
4. The gallery's **Info** and the builder's **Show saved prompt** are private review controls. Prompts not recorded by the exporter cannot be recovered. Exported image files retain their original metadata, which can include a prompt.

Gallery picks are stored by browser and address (use the same host and port for the gallery and its builder). Choosing, reviewing or exporting previews does not alter the source files or publish anything. The original filenames are not changed; exported copies use sequential plate filenames. No automatic renamer is enabled by this integration.

## Operations

The existing system service and port are unchanged: dl-gallery.service on 8060. The server module remains scripts/dl_gallery.py. The new, read-only /exhibit-builder route serves the sibling scripts/dl_gallery_exhibit.html. It adds no write API or Dashboard service. The builder can only fetch selected images from the existing same-origin gallery route.

For a basic post-restart check, open both / and /exhibit-builder; confirm the gallery header contains Exhibit builder, the image lightbox includes Keep for exhibit and the builder contains Load Downloads Gallery picks. Check that the systemd service is active. For rollback, restore the prior scripts/dl_gallery.py from the deployment backup, move the added builder and document out of the active tree, then restart only dl-gallery.service. No original media or Favorites data is part of the deployment.
