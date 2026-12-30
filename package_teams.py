import json
import os
import zipfile
from PIL import Image, ImageDraw, ImageFont

def generate_manifest():
    manifest_data = {
        "$schema": "https://developer.microsoft.com/en-us/json-schemas/teams/v1.16/MicrosoftTeams.schema.json",
        "manifestVersion": "1.16",
        "version": "1.0.6",
        "id": "b6e299a3-8c1a-4e4f-86ea-2959788a9b15",
        "packageName": "com.bqube.vira.freshservice.test",
        "developer": {
            "name": "Bqube Global IT Solution",
            "websiteUrl": "https://bqubeglobalitsolution.freshservice.com",
            "privacyUrl": "https://bqubeglobalitsolution.freshservice.com/privacy",
            "termsOfUseUrl": "https://bqubeglobalitsolution.freshservice.com/terms"
        },
        "icons": {
            "color": "color.png",
            "outline": "outline.png"
        },
        "name": {
            "short": "VIRA Test",
            "full": "VIRA Freshservice Test Agent"
        },
        "description": {
            "short": "VIRA is a Fresh Service AI Agent helper.",
            "full": "VIRA helps employees raise and track tickets, view assets, and request employee info."
        },
        "accentColor": "#0080FF",
        "bots": [
            {
                "botId": "b6e299a3-8c1a-4e4f-86ea-2959788a9b15",
                "scopes": [
                    "personal",
                    "team",
                    "groupchat"
                ],
                "supportsFiles": True,
                "isNotificationOnly": False
            }
        ],
        "permissions": [
            "identity",
            "messageTeamMembers"
        ],
        "validDomains": [
            "bqubeglobalitsolution.freshservice.com",
            "viratest.bqubeglobal.com"
        ]
    }
    return manifest_data

def create_color_icon(path):
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VIRA_Logo-removebg-preview.png")
    if os.path.exists(logo_path):
        try:
            print(f"Loading custom color logo from {logo_path}...")
            logo = Image.open(logo_path).convert("RGBA")
            canvas = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
            logo.thumbnail((96, 96), Image.Resampling.LANCZOS)
            offset = ((96 - logo.width) // 2, (96 - logo.height) // 2)
            canvas.paste(logo, offset, logo)
            canvas.save(path, "PNG")
            return
        except Exception as e:
            print(f"Error processing custom logo: {e}. Falling back to default generation.")
            
    img = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for r in range(48, 0, -1):
        factor = r / 48.0
        red = int(0 * factor + 0 * (1 - factor))
        green = int(128 * factor + 200 * (1 - factor))
        blue = int(255 * factor + 255 * (1 - factor))
        draw.ellipse([48 - r, 48 - r, 48 + r, 48 + r], fill=(red, green, blue, 255))
    draw.line([(30, 32), (48, 68), (66, 32)], fill=(255, 255, 255, 255), width=8, joint="round")
    img.save(path, "PNG")

def create_outline_icon(path):
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VIRA_Logo-removebg-preview.png")
    if os.path.exists(logo_path):
        try:
            print(f"Loading custom outline logo from {logo_path}...")
            logo = Image.open(logo_path).convert("RGBA")
            canvas = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
            logo.thumbnail((32, 32), Image.Resampling.LANCZOS)
            offset = ((32 - logo.width) // 2, (32 - logo.height) // 2)
            canvas.paste(logo, offset, logo)
            
            datas = canvas.getdata()
            new_data = []
            for item in datas:
                if item[3] > 0:
                    new_data.append((255, 255, 255, item[3]))
                else:
                    new_data.append(item)
            canvas.putdata(new_data)
            canvas.save(path, "PNG")
            return
        except Exception as e:
            print(f"Error processing custom outline logo: {e}. Falling back to default generation.")

    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.line([(10, 8), (16, 22), (22, 8)], fill=(255, 255, 255, 255), width=3, joint="round")
    img.save(path, "PNG")

def main():
    package_dir = "teams_package"
    os.makedirs(package_dir, exist_ok=True)
    
    manifest_path = os.path.join(package_dir, "manifest.json")
    color_icon_path = os.path.join(package_dir, "color.png")
    outline_icon_path = os.path.join(package_dir, "outline.png")
    
    print("Generating manifest.json...")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(generate_manifest(), f, indent=2)
        
    print("Generating color.png (96x96)...")
    create_color_icon(color_icon_path)
    
    print("Generating outline.png (32x32)...")
    create_outline_icon(outline_icon_path)
    
    zip_filename = "vira_teams_app.zip"
    print(f"Creating zip archive {zip_filename}...")
    with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zip_file:
        zip_file.write(manifest_path, "manifest.json")
        zip_file.write(color_icon_path, "color.png")
        zip_file.write(outline_icon_path, "outline.png")
        
    print("Teams App Package created successfully!")
    print(f"File location: {os.path.abspath(zip_filename)}")

if __name__ == "__main__":
    main()
